import os

from maxcompute_tea_openapi import models as open_api_models
from pyodps_catalog import models as catalog_api_models
from pyodps_catalog.client import Client


if __name__ == '__main__':
    # Live-service example: configuration comes from the environment so this file
    # can be imported and collected without credentials (CI does exactly that).
    access_key_id = os.getenv('ALIBABA_CLOUD_ACCESS_KEY_ID') or ''
    access_key_secret = os.getenv('ALIBABA_CLOUD_ACCESS_KEY_SECRET') or ''
    # endpoint should be like 'catalogapi.ap-southeast-5.maxcompute.aliyun.com'
    endpoint = os.getenv('CATALOG_ENDPOINT') or ''

    if not (access_key_id and access_key_secret and endpoint):
        print('SKIP: set ALIBABA_CLOUD_ACCESS_KEY_ID / ALIBABA_CLOUD_ACCESS_KEY_SECRET / CATALOG_ENDPOINT to run this live-service example')
        raise SystemExit(0)

    config = open_api_models.Config(
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        endpoint=endpoint,
    )
    client = Client(config)

    project_id = os.getenv('PROJECT') or ''
    schema_name = os.getenv('SCHEMA') or 'default'
    table_name = os.getenv('CATALOG_TABLE_NAME') or 'test_table'

    try:
        table = catalog_api_models.Table(
            project_id=project_id,
            schema_name=schema_name,
            table_name=table_name,
        )
        retrieved_table = client.get_table(table)
        print(f"table meta: {retrieved_table.to_map()}")

        retrieved_table.labels = {
            "label1": "value1",
            "label2": "value2"
        }
        client.update_table(retrieved_table)
        print(f"update table success")

        retrieved_table = client.get_table(table)
        print(f"table meta after update: {retrieved_table.to_map()}")

    except Exception as e:
        print(f"Error: {str(e)}")