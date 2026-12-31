from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from src.voice_agent import config
from src.voice_agent.database import _database_url
from tests.postgres_test_utils import _application_database_url


class DatabaseConfigurationTests(unittest.TestCase):
    def test_postgresql_url_is_normalized_to_psycopg_three(self) -> None:
        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://user:pass@localhost/help"}):
            self.assertEqual(
                _database_url(),
                "postgresql+psycopg://user:pass@localhost/help",
            )

    def test_exact_psycopg_three_driver_is_accepted(self) -> None:
        with patch.dict(
            os.environ,
            {"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/help"},
        ):
            self.assertEqual(
                _database_url(),
                "postgresql+psycopg://user:pass@localhost/help",
            )

    def test_unsupported_database_drivers_are_rejected_without_echoing_url(self) -> None:
        for url in (
            "postgresql+psycopg2://user:private@localhost/help",
            "postgresql+asyncpg://user:private@localhost/help",
            "sqlite:///private.db",
        ):
            with self.subTest(driver=url.split(":")[0]), patch.dict(
                os.environ, {"DATABASE_URL": url}
            ):
                with self.assertRaises(RuntimeError) as raised:
                    _database_url()
                self.assertNotIn("private", str(raised.exception))

    def test_missing_database_url_is_explicit(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is required"):
                _database_url()

    def test_local_dotenv_does_not_override_process_environment(self) -> None:
        with patch.object(config, "load_dotenv") as load_dotenv:
            config.load_local_environment()
        load_dotenv.assert_called_once_with(config.PROJECT_DIR / ".env", override=False)

    def test_integration_tests_accept_only_the_verified_application_endpoint(self) -> None:
        valid = "postgresql+psycopg://helpmate_app:private@127.0.0.1:5432/helpmate_db"
        with patch.dict(os.environ, {"DATABASE_URL": valid}):
            parsed = _application_database_url()
        self.assertEqual(parsed.database, "helpmate_db")
        self.assertEqual(parsed.username, "helpmate_app")
        self.assertEqual(parsed.host, "127.0.0.1")
        self.assertEqual(parsed.port, 5432)

        for url in (
            "postgresql+psycopg://helpmate_app:private@127.0.0.1:5432/other_db",
            "postgresql+psycopg://other_role:private@127.0.0.1:5432/helpmate_db",
            "postgresql+psycopg://helpmate_app:private@localhost:5432/helpmate_db",
        ):
            with self.subTest(target=url.split("@")[1]), patch.dict(
                os.environ, {"DATABASE_URL": url}
            ):
                with self.assertRaisesRegex(RuntimeError, "integration tests require"):
                    _application_database_url()


if __name__ == "__main__":
    unittest.main()
