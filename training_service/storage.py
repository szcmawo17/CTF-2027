from contextlib import closing, contextmanager
import sqlite3


@contextmanager
def public_reader(path):
    """Public views share this read connection. Private mutations use their own."""
    with closing(sqlite3.connect(path, timeout=2)) as db:
        protected = db.execute("SELECT 1 FROM defense WHERE id=1").fetchone() is not None
        if protected:
            db.execute("PRAGMA query_only=ON")
        yield db, protected
