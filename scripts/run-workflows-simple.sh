#!/usr/bin/env bash

set -euxo pipefail

cd "$(dirname "$0")/.."

case "${1:-local}" in
    local)
        # Edit catalog.yaml first if its local output and promotion roots are not disposable.
        cdor build tests/data/in/project-root/catalog.yaml --format json
        cdor build tests/data/in/project-root/catalog.yaml --format json
        cdor build tests/data/in/project-root/catalog.yaml --format json
        cdor clear tests/data/in/project-root/catalog.yaml --all --yes
        cdor build tests/data/in/project-root/catalog.yaml --format json
        cdor promote tests/data/in/project-root/catalog.yaml --tier test
        cdor promote tests/data/in/project-root/catalog.yaml --tier test
        cdor promote tests/data/in/project-root/catalog.yaml --tier prod
        cdor promote tests/data/in/project-root/catalog.yaml --tier prod
        ;;

    s3)
        # Edit catalog-s3.yaml first. Unedited placeholders fail before writing.
        cdor build tests/data/in/project-root/catalog-s3.yaml --format json
        cdor build tests/data/in/project-root/catalog-s3.yaml --format json
        cdor build tests/data/in/project-root/catalog-s3.yaml --format json
        cdor clear tests/data/in/project-root/catalog-s3.yaml --all --yes
        cdor build tests/data/in/project-root/catalog-s3.yaml --format json
        cdor promote tests/data/in/project-root/catalog-s3.yaml --tier test
        cdor promote tests/data/in/project-root/catalog-s3.yaml --tier test
        cdor promote tests/data/in/project-root/catalog-s3.yaml --tier prod
        cdor promote tests/data/in/project-root/catalog-s3.yaml --tier prod
        ;;

    *)
        echo 'Usage: scripts/test-workflows.sh [local|s3]' >&2
        exit 2
        ;;
esac
