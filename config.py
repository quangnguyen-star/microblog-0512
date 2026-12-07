import os
from dotenv import load_dotenv

basedir = os.path.abspath(os.path.dirname(__file__))
load_dotenv(os.path.join(basedir, '.env'))

DEV_SECRET_KEY = 'you-will-never-guess'
ENV_NAMES = ('development', 'staging', 'beta', 'production')
ON_VALUES = ('1', 'true', 'yes', 'on')
OFF_VALUES = ('0', 'false', 'no', 'off')


class ConfigError(Exception):
    pass


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or DEV_SECRET_KEY
    SERVER_NAME = os.environ.get('SERVER_NAME')
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', '').replace(
        'postgres://', 'postgresql://') or \
        'sqlite:///' + os.path.join(basedir, 'app.db')
    LOG_TO_STDOUT = os.environ.get('LOG_TO_STDOUT')
    MAIL_SERVER = os.environ.get('MAIL_SERVER')
    MAIL_PORT = int(os.environ.get('MAIL_PORT') or 25)
    MAIL_USE_TLS = os.environ.get('MAIL_USE_TLS') is not None
    MAIL_USERNAME = os.environ.get('MAIL_USERNAME')
    MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD')
    ADMINS = ['your-email@example.com']
    RESET_PASSWORD_TOKEN_EXPIRES = int(
        os.environ.get('RESET_PASSWORD_TOKEN_EXPIRES') or 3600)
    LANGUAGES = ['en', 'es']
    MS_TRANSLATOR_KEY = os.environ.get('MS_TRANSLATOR_KEY')
    MS_TRANSLATOR_URL = (os.environ.get('MS_TRANSLATOR_URL') or
                         'https://api.cognitive.microsofttranslator.com')
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
    GEMINI_MODEL = os.environ.get('GEMINI_MODEL') or 'gemini-flash-latest'
    GEMINI_API_URL = (os.environ.get('GEMINI_API_URL') or
                      'https://generativelanguage.googleapis.com/v1beta/models')
    GIPHY_API_KEY = os.environ.get('GIPHY_API_KEY')
    GIPHY_API_URL = (os.environ.get('GIPHY_API_URL') or
                     'https://api.giphy.com/v1/gifs/search')
    NAGER_API_URL = (os.environ.get('NAGER_API_URL') or
                     'https://date.nager.at/api/v3/AvailableCountries')
    ELASTICSEARCH_URL = os.environ.get('ELASTICSEARCH_URL')
    REDIS_URL = os.environ.get('REDIS_URL') or 'redis://'
    MODERATION_SWEEP_SECONDS = int(
        os.environ.get('MODERATION_SWEEP_SECONDS') or 900)
    AI_DAILY_CALL_CAP = int(os.environ.get('AI_DAILY_CALL_CAP') or 300)
    AI_SCORING_SECONDS = int(os.environ.get('AI_SCORING_SECONDS') or 60)
    AI_SCORING_TICK_LIMIT = int(os.environ.get('AI_SCORING_TICK_LIMIT') or 10)
    NAGER_HOLIDAYS_URL = (os.environ.get('NAGER_HOLIDAYS_URL') or
                          'https://date.nager.at/api/v3/PublicHolidays')
    EVENTS_JOB_SECONDS = int(os.environ.get('EVENTS_JOB_SECONDS') or 300)
    MESSAGE_PURGE_HOUR_UTC = int(
        os.environ.get('MESSAGE_PURGE_HOUR_UTC') or 3)
    PUBLIC_BASE_URL = os.environ.get('PUBLIC_BASE_URL') or \
        'http://localhost:5000'
    TRENDING_JOB_SECONDS = int(os.environ.get('TRENDING_JOB_SECONDS') or 300)
    FOR_YOU_JOB_SECONDS = int(os.environ.get('FOR_YOU_JOB_SECONDS') or 600)
    DIGEST_JOB_SECONDS = int(os.environ.get('DIGEST_JOB_SECONDS') or 60)
    ARTICLES_JOB_SECONDS = int(os.environ.get('ARTICLES_JOB_SECONDS') or 60)
    AGENTS_JOB_SECONDS = int(os.environ.get('AGENTS_JOB_SECONDS') or 60)
    PRACTICE_JOB_SECONDS = int(os.environ.get('PRACTICE_JOB_SECONDS') or 60)
    ROOMS_TICK_JOB_SECONDS = int(
        os.environ.get('ROOMS_TICK_JOB_SECONDS') or 60)
    ROOM_RECAPS_JOB_SECONDS = int(
        os.environ.get('ROOM_RECAPS_JOB_SECONDS') or 60)
    ROOM_ICE_SERVERS = [
        url.strip() for url in (
            os.environ.get('ROOM_ICE_SERVERS') or '').split(',')
        if url.strip()]
    CHAT_PURGE_JOB_SECONDS = int(
        os.environ.get('CHAT_PURGE_JOB_SECONDS') or 86400)
    RENEWALS_JOB_SECONDS = int(os.environ.get('RENEWALS_JOB_SECONDS') or 3600)
    PAYOUTS_JOB_SECONDS = int(os.environ.get('PAYOUTS_JOB_SECONDS') or 300)
    SPONSOR_OFFERS_JOB_SECONDS = int(
        os.environ.get('SPONSOR_OFFERS_JOB_SECONDS') or 300)
    SPONSOR_PACING_JOB_SECONDS = int(
        os.environ.get('SPONSOR_PACING_JOB_SECONDS') or 300)
    ANALYTICS_ROLLUP_JOB_SECONDS = int(
        os.environ.get('ANALYTICS_ROLLUP_JOB_SECONDS') or 900)
    ANALYTICS_PURGE_JOB_SECONDS = int(
        os.environ.get('ANALYTICS_PURGE_JOB_SECONDS') or 86400)
    ANALYTICS_EXPORTS_JOB_SECONDS = int(
        os.environ.get('ANALYTICS_EXPORTS_JOB_SECONDS') or 60)
    ANALYTICS_INSIGHTS_JOB_SECONDS = int(
        os.environ.get('ANALYTICS_INSIGHTS_JOB_SECONDS') or 3600)
    ARTICLE_TRUST_PROXY = (os.environ.get('ARTICLE_TRUST_PROXY') or ''
                           ).strip().lower() in ON_VALUES
    MAX_CONTENT_LENGTH = 6 * 1024 * 1024
    POSTS_PER_PAGE = 25


class Live:
    """A setting read from the environment each time the config is loaded.

    Plain class attributes are read once at import. The staging and production
    settings use this instead, so create_app sees the environment as it is when
    it is called, which is also what validate_config checks.
    """

    def __init__(self, read):
        self.read = read

    def __get__(self, instance, owner=None):
        return self.read()


def env_value(name):
    return (os.environ.get(name) or '').strip().lower()


class DeployedConfig(Config):
    """Shared by staging and production. Never resolved on its own."""
    env_name = None
    LOG_TO_STDOUT = Live(lambda: os.environ.get('LOG_TO_STDOUT') or '1')

    @classmethod
    def problems(cls):
        found = []
        secret_key = os.environ.get('SECRET_KEY')
        if not secret_key or secret_key == DEV_SECRET_KEY:
            found.append('SECRET_KEY is unset or the development default; '
                         'set it to a long random value')
        if not os.environ.get('DATABASE_URL'):
            found.append('DATABASE_URL is unset; %s has no SQLite fallback'
                         % cls.env_name)
        if os.environ.get('SERVER_NAME') is not None:
            found.append('SERVER_NAME is set; Flask would answer only that '
                         'host name and return 404 for every other one, '
                         'health checks included')
        return found


class StagingConfig(DeployedConfig):
    env_name = 'staging'


class ProductionConfig(DeployedConfig):
    env_name = 'production'
    SESSION_COOKIE_SECURE = Live(
        lambda: env_value('COOKIE_SECURE') not in OFF_VALUES)
    SESSION_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_SECURE = Live(
        lambda: env_value('COOKIE_SECURE') not in OFF_VALUES)
    REMEMBER_COOKIE_SAMESITE = 'Lax'

    @classmethod
    def problems(cls):
        found = super().problems()
        if env_value('SEED_TEST_USER') in ON_VALUES:
            found.append('SEED_TEST_USER is on; the seeded test users have '
                         'public passwords and must never reach production')
        return found


ENVIRONMENTS = {
    'development': Config,
    'staging': StagingConfig,
    'beta': StagingConfig,
    'production': ProductionConfig,
}


def config_for_env(name=None):
    """Return the config class for APP_ENV, or for `name` when it is given.

    Unset or empty means development, which is the plain Config.
    """
    if name is None:
        name = os.environ.get('APP_ENV')
    key = (name or '').strip().lower() or 'development'
    try:
        return ENVIRONMENTS[key]
    except KeyError:
        raise ConfigError('Unknown APP_ENV %r; allowed values are %s'
                          % (name, ', '.join(ENV_NAMES))) from None


def validate_config(config_class):
    """Raise ConfigError listing every problem the environment has for a
    staging or production config. Other configs have nothing to check."""
    if not issubclass(config_class, DeployedConfig):
        return
    found = config_class.problems()
    if found:
        raise ConfigError('Cannot start in %s:\n  - %s'
                          % (config_class.env_name, '\n  - '.join(found)))
