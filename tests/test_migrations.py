import logging

import pytest
from alembic.config import Config
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from hathor.client import HathorClient
from hathor.database.migrate import BASELINE_REVISION, MIGRATIONS_DIRECTORY, migrate
from hathor.database.tables import BASE
from hathor.exc import HathorException

LOGGER = logging.getLogger('test-migrations')

@pytest.fixture(name='make_engine')
def fixture_make_engine():
    # Python 3.13+ warns about sqlite connections that are garbage collected
    # open, and the suite turns warnings into errors
    engines = []
    def make(url='sqlite:///'):
        engine = create_engine(url)
        engines.append(engine)
        return engine
    yield make
    for engine in engines:
        engine.dispose()

def alembic_config():
    config = Config()
    config.set_main_option('script_location', str(MIGRATIONS_DIRECTORY))
    return config

HEAD_REVISION = ScriptDirectory.from_config(alembic_config()).get_current_head()

def legacy_database(engine):
    '''
    A database as `create_all` left it before migrations existed: the baseline
    schema and no alembic_version table
    '''
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes['connection'] = connection
        command.upgrade(config, BASELINE_REVISION)
        connection.execute(text('drop table alembic_version'))

def versions(engine):
    with engine.connect() as connection:
        return [row[0] for row in connection.execute(text('select version_num from alembic_version'))]

def test_fresh_database_gets_every_table(make_engine):
    engine = make_engine()
    migrate(engine, LOGGER)
    assert set(inspect(engine).get_table_names()) == {'alembic_version', 'podcast', 'podcast_episode', 'podcast_title_filter'}
    assert versions(engine) == [HEAD_REVISION]

def test_migrations_match_models(make_engine):
    # A model change without a revision shows up here as a diff
    engine = make_engine()
    migrate(engine, LOGGER)
    with engine.connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), BASE.metadata)
    assert not diff

def test_upgrade_twice_changes_nothing(make_engine):
    engine = make_engine()
    migrate(engine, LOGGER)
    migrate(engine, LOGGER)
    assert versions(engine) == [HEAD_REVISION]

def test_database_from_before_migrations_is_stamped_and_keeps_data(make_engine, tmp_path):
    engine = make_engine(f'sqlite:///{tmp_path}/old.db')
    legacy_database(engine)
    with engine.begin() as connection:
        connection.execute(text("insert into podcast (name, archive_type, broadcast_id) values ('keep me', 'rss', 'https://example.com/feed')"))
    assert 'alembic_version' not in inspect(engine).get_table_names()
    migrate(engine, LOGGER)
    assert versions(engine) == [HEAD_REVISION]
    with engine.connect() as connection:
        assert connection.execute(text('select name from podcast')).scalar() == 'keep me'

def test_database_missing_a_table_is_not_stamped(make_engine, tmp_path):
    engine = make_engine(f'sqlite:///{tmp_path}/old.db')
    legacy_database(engine)
    with engine.begin() as connection:
        connection.execute(text('drop table podcast_title_filter'))
    with pytest.raises(HathorException, match='podcast_title_filter'):
        migrate(engine, LOGGER)
    assert 'alembic_version' not in inspect(engine).get_table_names()

def test_database_missing_a_column_is_not_stamped(make_engine, tmp_path):
    engine = make_engine(f'sqlite:///{tmp_path}/old.db')
    with engine.begin() as connection:
        connection.execute(text('create table podcast (id integer primary key, name varchar)'))
        connection.execute(text('create table podcast_episode (id integer primary key)'))
        connection.execute(text('create table podcast_title_filter (id integer primary key)'))
    with pytest.raises(HathorException, match='missing columns'):
        migrate(engine, LOGGER)
    assert 'alembic_version' not in inspect(engine).get_table_names()

def test_client_migrates_a_file_database(make_engine, tmp_path):
    connection_string = f'sqlite:///{tmp_path}/hathor.db'
    legacy_database(make_engine(connection_string))
    client = HathorClient(database_connection_string=connection_string)
    try:
        assert versions(client.engine) == [HEAD_REVISION]
        assert not client.podcast_list()
    finally:
        client.close()

def test_baseline_downgrade_drops_every_table(make_engine):
    engine = make_engine()
    migrate(engine, LOGGER)
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes['connection'] = connection
        command.downgrade(config, 'base')
    assert set(inspect(engine).get_table_names()) == {'alembic_version'}

def test_podcast_image_migration_keeps_rows_and_downgrades(make_engine, tmp_path):
    engine = make_engine(f'sqlite:///{tmp_path}/old.db')
    legacy_database(engine)
    with engine.begin() as connection:
        connection.execute(text("insert into podcast (name, archive_type, broadcast_id) values ('keep me', 'rss', 'x')"))
    migrate(engine, LOGGER)
    with engine.connect() as connection:
        assert connection.execute(text('select name, image from podcast')).all() == [('keep me', None)]
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes['connection'] = connection
        command.downgrade(config, BASELINE_REVISION)
    assert 'image' not in {column['name'] for column in inspect(engine).get_columns('podcast')}
    with engine.connect() as connection:
        assert connection.execute(text('select name from podcast')).scalar() == 'keep me'


def upgrade_to(engine, revision):
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes['connection'] = connection
        command.upgrade(config, revision)

def seed_paths(engine, root, outside):
    with engine.begin() as connection:
        connection.execute(text("insert into podcast (id, name, archive_type, broadcast_id, file_location) values "
                                f"(1, 'in', 'rss', 'a', '{root}/in'), (2, 'out', 'rss', 'b', '{outside}/out'), (3, 'none', 'rss', 'c', null)"))
        connection.execute(text("insert into podcast_episode (id, download_url, podcast_id, file_path) values "
                                f"(1, 'u1', 1, '{root}/in/a.mp3'), (2, 'u2', 2, '{outside}/out/b.mp3'), (3, 'u3', 1, null)"))

def stored_paths(engine):
    with engine.connect() as connection:
        return (connection.execute(text('select file_location from podcast order by id')).scalars().all(),
                connection.execute(text('select file_path from podcast_episode order by id')).scalars().all())

def test_paths_become_relative_to_the_podcast_directory(make_engine, tmp_path):
    root, outside = tmp_path / 'library', tmp_path / 'elsewhere'
    engine = make_engine()
    upgrade_to(engine, '0002')
    seed_paths(engine, root, outside)
    migrate(engine, LOGGER, podcast_directory=root)
    # rows outside the podcast directory keep the absolute path they have always had
    assert stored_paths(engine) == (['in', f'{outside}/out', None], ['in/a.mp3', f'{outside}/out/b.mp3', None])
    assert versions(engine) == [HEAD_REVISION]

def test_paths_are_left_alone_without_a_podcast_directory(make_engine, tmp_path):
    root, outside = tmp_path / 'library', tmp_path / 'elsewhere'
    engine = make_engine()
    upgrade_to(engine, '0002')
    seed_paths(engine, root, outside)
    before = stored_paths(engine)
    migrate(engine, LOGGER)
    assert stored_paths(engine) == before

def test_a_path_through_a_symlink_to_the_podcast_directory_is_relative(make_engine, tmp_path):
    root = tmp_path / 'library'
    root.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(root)
    engine = make_engine()
    upgrade_to(engine, '0002')
    seed_paths(engine, link, tmp_path / 'elsewhere')
    migrate(engine, LOGGER, podcast_directory=root)
    assert stored_paths(engine)[1][0] == 'in/a.mp3'

def test_relative_paths_are_made_absolute_again_on_downgrade(make_engine, tmp_path):
    root, outside = tmp_path / 'library', tmp_path / 'elsewhere'
    engine = make_engine()
    upgrade_to(engine, '0002')
    seed_paths(engine, root, outside)
    before = stored_paths(engine)
    migrate(engine, LOGGER, podcast_directory=root)
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes['connection'] = connection
        config.attributes['podcast_directory'] = root
        command.downgrade(config, '0002')
    assert stored_paths(engine) == (before[0], before[1])

def test_downgrade_needs_the_podcast_directory_to_find_relative_paths(make_engine, tmp_path):
    engine = make_engine()
    upgrade_to(engine, '0002')
    seed_paths(engine, tmp_path / 'library', tmp_path / 'elsewhere')
    migrate(engine, LOGGER, podcast_directory=tmp_path / 'library')
    config = alembic_config()
    with pytest.raises(RuntimeError, match='needs podcast_directory'):
        with engine.begin() as connection:
            config.attributes['connection'] = connection
            command.downgrade(config, '0002')

def test_client_hands_its_podcast_directory_to_the_migration(tmp_path):
    root = tmp_path / 'library'
    connection_string = f'sqlite:///{tmp_path}/hathor.db'
    engine = create_engine(connection_string)
    upgrade_to(engine, '0002')
    seed_paths(engine, root, tmp_path / 'elsewhere')
    engine.dispose()
    client = HathorClient(podcast_directory=root, database_connection_string=connection_string)
    try:
        assert [pod['file_location'] for pod in client.podcast_list()][0] == 'in'
    finally:
        client.close()

def test_a_path_that_is_already_relative_is_left_alone(make_engine, tmp_path):
    engine = make_engine()
    upgrade_to(engine, '0002')
    with engine.begin() as connection:
        connection.execute(text("insert into podcast (id, name, archive_type, broadcast_id, file_location) values (1, 'a', 'rss', 'a', 'show')"))
    migrate(engine, LOGGER, podcast_directory=tmp_path)
    assert stored_paths(engine)[0] == ['show']
