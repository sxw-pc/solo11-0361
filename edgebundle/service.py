"""Wire independent release, inventory, and deployment handlers to the journal."""
from . import catalog, install, inventory, recovery, slots
from .store import execute, initialize

HANDLERS = {**catalog.HANDLERS, **inventory.HANDLERS, **install.HANDLERS, **recovery.HANDLERS, **slots.HANDLERS}


class Service:
    def __init__(self, db):
        self.db = db
        initialize(db)

    def command(self, action, request_id, payload):
        return execute(self.db, HANDLERS, action, request_id, payload)
