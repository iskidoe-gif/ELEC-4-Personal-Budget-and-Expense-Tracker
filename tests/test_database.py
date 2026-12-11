import unittest
from unittest.mock import ANY, Mock, patch

from database import PostgresConnection, connect_database


class TestPostgresConnection(unittest.TestCase):
    @patch("database.psycopg.connect")
    def test_postgres_url_uses_dict_rows_and_normalizes_legacy_scheme(self, connect):
        connection = Mock()

        connect.return_value = connection
        result = connect_database("postgres://user:password@host/database")

        connect.assert_called_once_with(
            "postgresql://user:password@host/database",
            row_factory=ANY,
        )
        self.assertIsInstance(result, PostgresConnection)

    def test_postgres_connection_translates_sqlite_placeholders(self):
        connection = Mock()
        database = PostgresConnection(connection)
        parameters = (42,)

        database.execute("SELECT id FROM users WHERE id = ?", parameters)

        connection.execute.assert_called_once_with(
            "SELECT id FROM users WHERE id = %s", parameters
        )


if __name__ == "__main__":
    unittest.main()
