"""Define package-wide metadata defaults and compatibility policy."""

from botocore.exceptions import BotoCoreError, ClientError

# Command-line behavior
CLI_ERRORS = (OSError, ValueError, NotImplementedError, BotoCoreError, ClientError)

# Source configuration and catalog naming
COLLECTION_CSV_FILENAME = "collection.csv"
COLLECTION_CONFIG_FILENAME = "collection-config.yaml"
ITEM_CSV_FILENAME = "item.csv"
CONFIG_FILENAMES = frozenset({COLLECTION_CSV_FILENAME, COLLECTION_CONFIG_FILENAME, ITEM_CSV_FILENAME})
COLLECTION_CSV_COLUMNS = ("path", "description", "role", "ruleset")
CATALOG_DESCRIPTORS = ("id", "title", "description")
BUILD_CATALOG_TYPE = "development"

# STAC output defaults and compatibility policy
STAC_VERSION = "1.1.0"
LEGACY_STAC_VERSION = "1.0.0"
SUPPORTED_STAC_VERSIONS = ("1.1.0",)
DEFAULT_LICENSE = "proprietary"
DEFAULT_ASSET_ROLE = "data"
DEFAULT_ASSET_KEY = "asset"
DEFAULT_ITEM_GEOMETRY_MODE = "features"
ITEM_ID_LABEL_LENGTH = 48
ITEM_ID_HASH_LENGTH = 10
BBOX_2D_SIZE = 4
BBOX_3D_SIZE = 6
COLLECTION_SIGNATURE = "stacador:signature"

# Geospatial formats and coordinate systems
PARQUET_TYPE = "application/vnd.apache.parquet"
DATABASE_EXTENSIONS = (".gpkg", ".gdb")
PARQUET_SUFFIXES = frozenset({".parquet", ".pq"})
WGS84_CRS = "EPSG:4326"
EQUAL_AREA_CRS = "EPSG:6933"
WGS84_WORLD_BOUNDS = (-180.0, -90.0, 180.0, 90.0)

# Path and archive conventions
ZIP_MEMBER_SEPARATOR = ".zip/"
GDB_PATH_SEPARATOR = ".gdb/"
UNSAFE_PATH_SEGMENTS = frozenset({"", ".", ".."})

# S3 result codes
S3_MISSING_OBJECT_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
S3_MISSING_TARGET_CODES = S3_MISSING_OBJECT_CODES | {"NoSuchVersion", "NoSuchBucket"}

# Media types
JSON_MEDIA_TYPE = "application/json"
GEOJSON_MEDIA_TYPE = "application/geo+json"
CSV_MEDIA_TYPE = "text/csv"
STAC_DOCUMENT_TYPES = frozenset({JSON_MEDIA_TYPE, GEOJSON_MEDIA_TYPE})

# STAC extensions and link relations
VERSION_EXTENSION = "https://stac-extensions.github.io/version/v1.2.0/schema.json"
LATEST_VERSION_REL = "latest-version"
PREDECESSOR_REL = "predecessor-version"
PROMOTED_FROM_REL = "promoted-from"
PROMOTION_LOG_REL = "promotion-log"

# FFRD metadata fields
FFRD = "ffrd"
FFRD_CATALOG_TYPE = "catalog_type"
FFRD_DECISION_STATUS = "decision_status"
FFRD_DATASET_REFS = "dataset_refs"

# Document fields written by stacador
SOURCE_PATH = "source:path"
WARNING_COUNTS = "warning-counts"
PROMOTION_PREFIX = "promotion:"
PROMOTION_RUN_ID = "promotion:run_id"
PROMOTION_TIER = "promotion:tier"
PROMOTION_SOURCE_ROOTS = "promotion:source_roots"

# Promotion concurrency and diagnostics
PROMOTION_WORKERS_MIN = 1
PROMOTION_WORKERS_DEFAULT = 8
PROMOTION_WORKERS_MAX = 64
PROMOTION_ERROR_PREVIEW_LIMIT = 5

# GitHub skeleton access
GITHUB_URL = "https://github.com/"
GITHUB_API_URL = "https://api.github.com"
HTTP_USER_AGENT = "stacador"
HTTP_TIMEOUT_SECONDS = 30
