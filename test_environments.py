#!/usr/bin/env python
from contextlib import contextmanager
import logging
import os
import unittest
from unittest import mock
from app import create_app
import config
from config import (Config, ConfigError, ProductionConfig, StagingConfig,
                    config_for_env)
import seed

MANAGED_KEYS = ('APP_ENV', 'SECRET_KEY', 'DATABASE_URL', 'SERVER_NAME',
                'SEED_TEST_USER', 'COOKIE_SECURE', 'LOG_TO_STDOUT')
VALID = {'SECRET_KEY': 'test-secret', 'DATABASE_URL': 'sqlite://'}


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


@contextmanager
def environment(**values):
    """Run with exactly these managed variables set, then restore them all."""
    with mock.patch.dict(os.environ):
        for key in MANAGED_KEYS:
            os.environ.pop(key, None)
        os.environ.update(values)
        yield


class EnvironmentCase(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger('app')
        self.addCleanup(setattr, logger, 'handlers', logger.handlers[:])
        self.addCleanup(logger.setLevel, logger.level)


class ResolutionCase(EnvironmentCase):
    def test_unset_resolves_to_plain_config(self):
        with environment():
            self.assertIs(config_for_env(), Config)

    def test_development_and_empty_resolve_to_plain_config(self):
        for value in ('development', 'Development', '', '  '):
            with self.subTest(value=value), environment(APP_ENV=value):
                self.assertIs(config_for_env(), Config)

    def test_staging_resolves_to_staging_config(self):
        with environment(APP_ENV='staging'):
            self.assertIs(config_for_env(), StagingConfig)

    def test_beta_is_an_alias_of_staging(self):
        with environment(APP_ENV='beta'):
            self.assertIs(config_for_env(), StagingConfig)

    def test_production_resolves_to_production_config(self):
        with environment(APP_ENV='production'):
            self.assertIs(config_for_env(), ProductionConfig)

    def test_value_is_trimmed_and_not_case_sensitive(self):
        with environment(APP_ENV=' Production '):
            self.assertIs(config_for_env(), ProductionConfig)

    def test_name_argument_wins_over_the_environment(self):
        with environment(APP_ENV='production'):
            self.assertIs(config_for_env('staging'), StagingConfig)

    def test_unknown_value_names_the_allowed_values(self):
        with environment(APP_ENV='nope'):
            with self.assertRaises(ConfigError) as caught:
                config_for_env()
        message = str(caught.exception)
        self.assertIn('nope', message)
        for allowed in ('development', 'staging', 'beta', 'production'):
            self.assertIn(allowed, message)

    def test_create_app_refuses_an_unknown_value(self):
        with environment(APP_ENV='nope', **VALID):
            with self.assertRaises(ConfigError):
                create_app()

    def test_environment_configs_extend_plain_config(self):
        self.assertTrue(issubclass(StagingConfig, Config))
        self.assertTrue(issubclass(ProductionConfig, Config))

    def test_explicit_class_ignores_the_environment(self):
        with environment(APP_ENV='production'):
            app = create_app(TestConfig)
        self.assertTrue(app.config['TESTING'])
        self.assertFalse(app.config['SESSION_COOKIE_SECURE'])
        self.assertIsNone(app.config['SESSION_COOKIE_SAMESITE'])


class ValidationCase(EnvironmentCase):
    def test_production_without_secret_key_and_database_names_both(self):
        with environment(APP_ENV='production'):
            with self.assertRaises(ConfigError) as caught:
                create_app()
        message = str(caught.exception)
        self.assertIn('SECRET_KEY', message)
        self.assertIn('DATABASE_URL', message)

    def test_staging_without_secret_key_and_database_names_both(self):
        with environment(APP_ENV='staging'):
            with self.assertRaises(ConfigError) as caught:
                create_app()
        message = str(caught.exception)
        self.assertIn('SECRET_KEY', message)
        self.assertIn('DATABASE_URL', message)

    def test_development_secret_key_is_refused(self):
        values = dict(VALID, SECRET_KEY=config.DEV_SECRET_KEY)
        with environment(APP_ENV='production', **values):
            with self.assertRaises(ConfigError) as caught:
                create_app()
        self.assertIn('SECRET_KEY', str(caught.exception))
        self.assertNotIn('DATABASE_URL', str(caught.exception))

    def test_empty_secret_key_is_refused(self):
        values = dict(VALID, SECRET_KEY='')
        with environment(APP_ENV='staging', **values):
            with self.assertRaises(ConfigError) as caught:
                create_app()
        self.assertIn('SECRET_KEY', str(caught.exception))

    def test_database_url_has_no_sqlite_fallback(self):
        with environment(APP_ENV='staging', SECRET_KEY='test-secret'):
            with self.assertRaises(ConfigError) as caught:
                create_app()
        self.assertIn('DATABASE_URL', str(caught.exception))
        self.assertNotIn('SECRET_KEY', str(caught.exception))

    def test_server_name_is_refused(self):
        for env in ('staging', 'production'):
            with self.subTest(env=env):
                with environment(APP_ENV=env, SERVER_NAME='example.com',
                                 **VALID):
                    with self.assertRaises(ConfigError) as caught:
                        create_app()
                self.assertIn('SERVER_NAME', str(caught.exception))

    def test_empty_server_name_is_refused_too(self):
        with environment(APP_ENV='production', SERVER_NAME='', **VALID):
            with self.assertRaises(ConfigError):
                create_app()

    def test_every_problem_is_listed_at_once(self):
        with environment(APP_ENV='production', SERVER_NAME='example.com',
                         SEED_TEST_USER='1'):
            with self.assertRaises(ConfigError) as caught:
                create_app()
        message = str(caught.exception)
        for name in ('SECRET_KEY', 'DATABASE_URL', 'SERVER_NAME',
                     'SEED_TEST_USER'):
            self.assertIn(name, message)

    def test_valid_staging_and_production_start(self):
        for env in ('staging', 'beta', 'production'):
            with self.subTest(env=env):
                with environment(APP_ENV=env, **VALID):
                    app = create_app()
                self.assertFalse(app.testing)


class SeedFlagCase(EnvironmentCase):
    def test_staging_allows_seeding(self):
        with environment(APP_ENV='staging', SEED_TEST_USER='1', **VALID):
            self.assertIsNotNone(create_app())

    def test_production_refuses_a_truthy_flag(self):
        for value in ('1', 'true', 'TRUE', 'yes', 'on'):
            with self.subTest(value=value):
                with environment(APP_ENV='production', SEED_TEST_USER=value,
                                 **VALID):
                    with self.assertRaises(ConfigError) as caught:
                        create_app()
                self.assertIn('SEED_TEST_USER', str(caught.exception))

    def test_production_accepts_a_falsy_or_missing_flag(self):
        for value in (None, '', '0', 'false'):
            extra = {} if value is None else {'SEED_TEST_USER': value}
            with self.subTest(value=value):
                with environment(APP_ENV='production', **VALID, **extra):
                    self.assertIsNotNone(create_app())


class LoggingCase(EnvironmentCase):
    def test_staging_and_production_log_to_stdout_by_default(self):
        for env in ('staging', 'production'):
            with self.subTest(env=env):
                with environment(APP_ENV=env, **VALID):
                    app = create_app()
                self.assertTrue(app.config['LOG_TO_STDOUT'])

    def test_an_explicit_value_is_kept(self):
        with environment(APP_ENV='production', LOG_TO_STDOUT='yes', **VALID):
            app = create_app()
        self.assertEqual(app.config['LOG_TO_STDOUT'], 'yes')


class CookieCase(EnvironmentCase):
    def production_app(self, **extra):
        with environment(APP_ENV='production', **VALID, **extra):
            return create_app()

    def test_production_cookies_are_secure_and_lax(self):
        app = self.production_app()
        self.assertIs(app.config['SESSION_COOKIE_SECURE'], True)
        self.assertEqual(app.config['SESSION_COOKIE_SAMESITE'], 'Lax')
        self.assertIs(app.config['REMEMBER_COOKIE_SECURE'], True)
        self.assertEqual(app.config['REMEMBER_COOKIE_SAMESITE'], 'Lax')

    def test_cookie_secure_zero_turns_secure_off_and_keeps_lax(self):
        for value in ('0', 'false', 'No', 'off'):
            with self.subTest(value=value):
                app = self.production_app(COOKIE_SECURE=value)
                self.assertIs(app.config['SESSION_COOKIE_SECURE'], False)
                self.assertIs(app.config['REMEMBER_COOKIE_SECURE'], False)
                self.assertEqual(app.config['SESSION_COOKIE_SAMESITE'], 'Lax')
                self.assertEqual(app.config['REMEMBER_COOKIE_SAMESITE'],
                                 'Lax')

    def test_other_cookie_secure_values_stay_secure(self):
        for value in ('1', 'true', '', 'garbage'):
            with self.subTest(value=value):
                app = self.production_app(COOKIE_SECURE=value)
                self.assertIs(app.config['SESSION_COOKIE_SECURE'], True)
                self.assertIs(app.config['REMEMBER_COOKIE_SECURE'], True)

    def test_staging_cookies_are_not_forced_secure(self):
        with environment(APP_ENV='staging', **VALID):
            app = create_app()
        self.assertFalse(app.config['SESSION_COOKIE_SECURE'])


class SeedScriptCase(EnvironmentCase):
    def run_main(self, **env):
        with environment(**env):
            with mock.patch.object(seed, 'create_app') as create_app_mock, \
                    mock.patch.object(seed, 'seed') as seed_mock:
                status = seed.main()
        return status, create_app_mock, seed_mock

    def test_refuses_in_production_without_touching_anything(self):
        status, create_app_mock, seed_mock = self.run_main(
            APP_ENV='production', **VALID)
        self.assertNotEqual(status, 0)
        create_app_mock.assert_not_called()
        seed_mock.assert_not_called()

    def test_refuses_in_production_even_without_the_flag_or_keys(self):
        status, create_app_mock, seed_mock = self.run_main(
            APP_ENV='production')
        self.assertNotEqual(status, 0)
        create_app_mock.assert_not_called()
        seed_mock.assert_not_called()

    def test_seeds_outside_production(self):
        for env in ({}, {'APP_ENV': 'development'}, {'APP_ENV': 'staging'},
                    {'APP_ENV': 'beta'}):
            with self.subTest(env=env):
                status, create_app_mock, seed_mock = self.run_main(**env)
                self.assertEqual(status, 0)
                create_app_mock.assert_called_once_with()
                seed_mock.assert_called_once_with()


if __name__ == '__main__':
    unittest.main(verbosity=2)
