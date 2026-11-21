import argparse
import json

from src.spl.api.app import create_app
from src.spl.ingestion.wire import DecisionRequest
from src.spl.registry.config import Settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('document', choices=['openapi', 'decision-request'])
    args = parser.parse_args()
    if args.document == 'openapi':
        settings = Settings('postgresql+psycopg://', 'unused', b'', b'', b'', 'unused', 'unused', 'unused')
        document = create_app(settings).openapi()
    else:
        document = {'$schema': 'https://json-schema.org/draft/2020-12/schema', **DecisionRequest.model_json_schema()}
    print(json.dumps(document, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()
