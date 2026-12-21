import os

# Matches the db service in docker-compose.yml; CI or a developer can override it.
os.environ.setdefault("DATABASE_URL", "postgresql://intake:intake@127.0.0.1:5433/intake")
