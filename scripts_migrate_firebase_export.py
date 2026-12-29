"""Import a Firebase RTDB JSON export into MongoDB's logical-path collection.

Usage: MONGODB_URI=... DATABASE_NAME=mf_drama_bot python scripts_migrate_firebase_export.py export.json
The import is idempotent (upserts by path). Keep the export private.
"""
import argparse, json, os
from database.mongodb import initialize_mongodb

def flatten(value, prefix=''):
    if isinstance(value, dict):
        if not value and prefix: yield prefix, {}
        for key, child in value.items():
            path=f'{prefix}/{key}' if prefix else str(key)
            yield from flatten(child,path)
    elif prefix:
        yield prefix,value

def main():
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('export_json'); args=parser.parse_args()
    with open(args.export_json,encoding='utf-8') as f: data=json.load(f)
    db=initialize_mongodb(); collection=db.kv; batch=[]; count=0
    from pymongo import UpdateOne
    for path,value in flatten(data):
        batch.append(UpdateOne({'path':path},{'$set':{'value':value},'$setOnInsert':{'revision':0}},upsert=True))
        if len(batch)>=1000:
            collection.bulk_write(batch,ordered=False); count+=len(batch); batch=[]
    if batch: collection.bulk_write(batch,ordered=False); count+=len(batch)
    print(f'Imported/upserted {count} logical records into {db.name}.')
if __name__=='__main__': main()
