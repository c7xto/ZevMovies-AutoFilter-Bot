import os
import unittest
from unittest.mock import patch

from database.db import Database


class OperationsUriDefaultTests(unittest.TestCase):
    def test_operations_uri_defaults_to_database_uri(self):
        env = {"DATABASE_URI": "mongodb://localhost:27017", "OPERATIONS_DATABASE_URI": "", "DB_NAME_PREFIX": ""}
        with patch.dict(os.environ, env):
            database = Database()
        self.assertEqual(database.operations_uri, "mongodb://localhost:27017")
        self.assertEqual(database.operations_db.name, "MovieHub_Operations")
        self.assertEqual(database.dbs[0].name, "MovieHub_Cluster_1")
        self.assertIsNotNone(database.registry_col)

    def test_database_name_prefix_is_configurable(self):
        env = {"DATABASE_URI": "mongodb://localhost:27017", "OPERATIONS_DATABASE_URI": "", "DB_NAME_PREFIX": "MyBot"}
        with patch.dict(os.environ, env):
            database = Database()
        self.assertEqual(database.operations_db.name, "MyBot_Operations")
        self.assertEqual(database.dbs[0].name, "MyBot_Cluster_1")


if __name__ == "__main__":
    unittest.main()
