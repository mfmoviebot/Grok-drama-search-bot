"""MongoDB startup compatibility wrapper."""
from database.mongodb import initialize_mongodb

def initialize_database(cfg=None):
    return initialize_mongodb()
