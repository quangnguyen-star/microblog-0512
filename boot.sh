#!/bin/bash
# this script is used to boot a Docker container
while true; do
    flask db upgrade
    if [[ "$?" == "0" ]]; then
        break
    fi
    echo Deploy command failed, retrying in 5 secs...
    sleep 5
done
if [[ "$SEED_TEST_USER" == "1" || "$SEED_TEST_USER" == "true" ]]; then
    if ! python seed.py; then
        echo Seeding the test user failed, continuing without it
    fi
fi
exec gunicorn -b "0.0.0.0:${PORT:-5000}" --workers 1 --threads 16 --timeout 135 --access-logfile - --error-logfile - microblog:app
