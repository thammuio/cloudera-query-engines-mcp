"""How each engine spells the same request.

Hive and Impala are close enough to share one set of statements. Trino differs in
three ways: names are quoted with double quotes, every table lives in a catalog
(`catalog.schema.table`), and Iceberg tables and plain Hive tables sit in two
different catalogs ("iceberg" and "hive") that cannot read each other's tables.
"""

from . import sql


class Dialect:
    """Hive (and the base for the others). `database` is a database name."""

    quote_char = "`"
    distinct = "COUNT(DISTINCT {c})"
    simple_types = ("tinyint", "smallint", "int", "bigint", "float", "double", "decimal", "string",
                    "varchar", "char", "date", "timestamp", "boolean")  # fmt: skip

    def name(self, *parts: str) -> str:
        return sql.quote(*parts, char=self.quote_char)

    def column(self, name: str) -> str:
        """A single column name, quoted as it is (never split into parts)."""
        return sql.quote(name, char=self.quote_char)

    def places(self, database: str) -> list[str]:
        """Where a table of this database may live. One place, except on Trino."""
        return [database]

    def is_wrong_place(self, error: Exception) -> bool:
        return False

    def databases(self) -> str:
        return "SHOW DATABASES"

    def tables(self, database: str, pattern: str) -> str:
        like = f" LIKE '{pattern}'" if pattern else ""
        return f"SHOW TABLES IN {self.name(database)}{like}"

    def describe(self, place: str, table: str) -> str:
        return f"DESCRIBE FORMATTED {self.name(place, table)}"

    def columns(self, place: str, table: str) -> str:
        return f"DESCRIBE {self.name(place, table)}"

    def create(self, place: str, table: str) -> str:
        return f"SHOW CREATE TABLE {self.name(place, table)}"

    def preview(self, place: str, table: str, rows: int) -> str:
        return f"SELECT * FROM {self.name(place, table)} LIMIT {rows}"

    def partitions(self, place: str, table: str) -> str:
        return f"SHOW PARTITIONS {self.name(place, table)}"

    def iceberg(self, place: str, table: str, metadata: str) -> str:
        return f"SELECT * FROM {self.name(place, table)}.{metadata}"

    def is_iceberg(self, place: str, details: list[list[str]]) -> bool:
        return any("iceberg" in cell.lower() for row in details for cell in row)


class Impala(Dialect):
    distinct = "NDV({c})"  # a fast estimate


class Trino(Dialect):
    """`database` is a schema name, or `catalog.schema` to be explicit."""

    quote_char = '"'
    distinct = "approx_distinct({c})"
    simple_types = ("tinyint", "smallint", "integer", "bigint", "real", "double", "decimal", "varchar",
                    "char", "date", "timestamp", "boolean")  # fmt: skip

    def __init__(self, catalog: str):
        self.catalog = catalog  # the catalog used for listing schemas and tables

    def name(self, *parts: str) -> str:
        # "catalog.schema" arrives as one part: split it so each piece is quoted on its own.
        return super().name(*[piece for part in parts for piece in part.split(".")])

    def places(self, database: str) -> list[str]:
        if "." in database:
            return [database]
        return [f"iceberg.{database}", f"hive.{database}"]  # try Iceberg first, then plain Hive

    def is_wrong_place(self, error: Exception) -> bool:
        text = str(error)
        return "Not an Iceberg table" in text or "Cannot query Iceberg table" in text

    def databases(self) -> str:
        return f"SHOW SCHEMAS FROM {self.name(self.catalog)}"

    def tables(self, database: str, pattern: str) -> str:
        place = database if "." in database else f"{self.catalog}.{database}"
        like = f" LIKE '{pattern.replace('*', '%')}'" if pattern else ""
        return f"SHOW TABLES FROM {self.name(place)}{like}"

    def describe(self, place: str, table: str) -> str:
        return f"DESCRIBE {self.name(place, table)}"

    def partitions(self, place: str, table: str) -> str:
        return self.iceberg(place, table, "partitions")

    def iceberg(self, place: str, table: str, metadata: str) -> str:
        sql.quote(table)  # check the name before building the special "table$metadata" form
        return f'SELECT * FROM {self.name(place)}."{table}${metadata}"'

    def is_iceberg(self, place: str, details: list[list[str]]) -> bool:
        return place.startswith("iceberg.")


def for_engine(name: str, catalog: str = "hive") -> Dialect:
    return {"impala": Impala(), "trino": Trino(catalog)}.get(name, Dialect())
