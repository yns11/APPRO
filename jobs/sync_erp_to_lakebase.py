"""Job Databricks : copie des faits ERP (Unity Catalog) vers les tables ``erp_*`` de Lakebase.

Pour chaque table de faits configurée (commandes, réceptions, consommation réelle, DESADV, PDP, prix) :

1. le SQL de correspondance de ``backend/appro/data/erp_sql.py`` est exécuté par Spark sur les
   extractions (``commandes_edi``, ``recep_edi``…) ;
2. les lignes sont écrites dans la table ``erp_<nom>`` de la base applicative, **dans une seule
   transaction** : ``DELETE`` puis ``COPY``. Les lecteurs (l'application) voient l'ancienne copie
   jusqu'au commit ; une exécution interrompue laisse la copie précédente intacte ;
3. ``erp_sync_log`` reçoit l'horodatage et le nombre de lignes (affiché dans /api/health).

Les tables ``erp_*`` sont **créées par l'application** à son démarrage (elle en est propriétaire)
et le droit d'y écrire est accordé au rôle ``APPRO_SYNC_ROLE`` par l'application elle-même :
déployer et démarrer l'application **avant** la première exécution du job.

Exécution ::

    databricks bundle run appro_sync_erp -t dev --profile <PROFIL>
    # ou, en local contre un Postgres (PGHOST / PGUSER / PGPASSWORD) :
    python jobs/sync_erp_to_lakebase.py --catalog … --schema … --branch … --endpoint …
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path


def _amorcer_chemin_projet() -> Path:
    """Place la racine du dépôt (et backend/) dans ``sys.path``.

    Une tâche ``spark_python_task`` évalue le fichier sans la racine du bundle dans ``sys.path`` ;
    sur calcul serverless ``__file__`` peut manquer.  Volontairement dupliqué, non importé : une
    fonction partagée devrait elle-même être importée, ce qui est précisément ce qui échoue avant.
    """
    candidats: list[Path] = []
    fichier = globals().get("__file__")
    if fichier:
        candidats.append(Path(fichier).resolve())
    try:
        import inspect
        candidats.append(Path(inspect.currentframe().f_code.co_filename).resolve())  # type: ignore[union-attr]
    except Exception:
        pass
    if sys.argv and sys.argv[0]:
        candidats.append(Path(sys.argv[0]).resolve())
    candidats.append(Path.cwd().resolve())
    for candidat in candidats:
        for base in (candidat, *candidat.parents):
            if (base / "backend" / "appro" / "data" / "erp_sql.py").is_file():
                for p in (str(base), str(base / "backend"), str(base / "jobs")):
                    if p not in sys.path:
                        sys.path.insert(0, p)
                return base
    raise RuntimeError("Racine du projet introuvable : le bundle a-t-il été synchronisé en entier ? "
                       f"(pistes : {[str(c) for c in candidats]})")


RACINE = _amorcer_chemin_projet()

from lakebase import conninfo  # noqa: E402

from appro.data.erp_sql import (  # noqa: E402
    ORDERS_HOUR_COLUMN,
    ErpTables,
    carry_first_seen,
    fact_queries,
    source_of,
    with_source_columns,
)
from appro.data.schemas import TABLES  # noqa: E402

LOGGER = logging.getLogger("appro.sync")
LOG_EVERY = 50_000


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--catalog", default="emotors_data_champions")
    p.add_argument("--schema", default="silver_erp_ye")
    p.add_argument("--orders-table", default="commandes_edi")
    p.add_argument("--receipts-table", default="recep_edi")
    p.add_argument("--consumption-table", default="", help="table UC de consommation réelle par composant (article_id, date, qty) ; vide = aucune")
    p.add_argument("--desadv-table", default="desadv_edi", help="table UC des avis d'expédition (DESADV) ; vide = aucune")
    p.add_argument("--prices-table", default="silver_base_article", help="table UC des articles avec std_cost_price (prix en euros) ; vide = aucune")
    p.add_argument("--stock-table", default="stock_snapshot", help="table UC du snapshot quotidien de stock physique (item_id, snapshot_date, entrepot, stock_physique) ; vide = aucune")
    p.add_argument("--stock-warehouses", default="B06,B06VRAC", help="entrepôts sommés dans le stock ERP, séparés par des virgules")
    p.add_argument("--stock-history-days", type=int, default=400, help="jours de snapshots de stock ERP copiés (historique de la dérive et de la courbe)")
    p.add_argument("--branch", default="", help="projects/<projet>/branches/<branche>")
    p.add_argument("--endpoint", default="", help="projects/<projet>/branches/<branche>/endpoints/<endpoint>")
    p.add_argument("--pg-host", default="", help="hôte Lakebase si la découverte est impossible")
    p.add_argument("--pg-user", default="")
    p.add_argument("--pg-database", default="databricks_postgres")
    p.add_argument("--pg-schema", default="appro", help="schéma Postgres de l'application (APPRO_DB_SCHEMA)")
    p.add_argument("--tables", default="", help="sous-ensemble (fct_purchase_orders,fct_receipts…) ; vide = toutes")
    p.add_argument("--run-id", default="")
    return p


def _spark():
    try:
        from pyspark.sql import SparkSession
        return SparkSession.builder.getOrCreate()
    except Exception:  # pragma: no cover - local run with Databricks Connect
        from databricks.connect import DatabricksSession
        return DatabricksSession.builder.getOrCreate()


def _table_exists(spark, fqn: str) -> bool:
    try:
        return spark.catalog.tableExists(fqn.replace("`", ""))
    except Exception:
        return False


def _columns_of(spark, fqn: str) -> list[str]:
    """Columns of a source table, read before building the queries so that an optional column (``Heure_debut``) is
    only selected when the extraction carries it ; unreadable : the full extraction is assumed."""
    try:
        return list(spark.table(fqn.replace("`", "")).columns)
    except Exception:
        return [ORDERS_HOUR_COLUMN]


def _check_sources(spark, tables: ErpTables) -> None:
    """Fail once, naming every missing source, rather than one table per run."""
    missing = [fqn for fqn in (tables.fqn(tables.orders), tables.fqn(tables.receipts)) if not _table_exists(spark, fqn)]
    for opt in (tables.consumption, tables.desadv, tables.prices, tables.stock):
        if opt and not _table_exists(spark, tables.fqn(opt)):
            missing.append(tables.fqn(opt))
    if missing:
        raise RuntimeError("Tables source introuvables (catalogue / schéma / droits SELECT) : " + ", ".join(missing))


def _check_targets(conn, pg_schema: str, names: list[str]) -> None:
    from psycopg import sql
    with conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (pg_schema,))
        present = {r[0] for r in cur.fetchall()}
    missing = [n for n in names + ["erp_sync_log"] if n not in present]
    if missing:
        raise RuntimeError("Tables cibles absentes de Lakebase : " + ", ".join(missing) +
                           ". C'est l'application qui crée les tables erp_* à son démarrage et accorde l'écriture au rôle "
                           "APPRO_SYNC_ROLE : déployer et démarrer l'application d'abord (une version qui connaît ces tables), "
                           "vérifier /api/health, puis relancer le job.")
    _ = sql  # imported for symmetry with the writers


def bump_data_version(conn, pg_schema: str) -> None:
    """Tell the application that its facts changed : the shared counter every worker checks before serving a
    cached calculation is incremented (``app_meta.data_version``, created by the application)."""
    from psycopg import sql
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(sql.SQL(
            "INSERT INTO {}.app_meta (key, value) VALUES ('data_version', '1') "
            "ON CONFLICT (key) DO UPDATE SET value = (CAST(app_meta.value AS INTEGER) + 1)::text").format(sql.Identifier(pg_schema)))


def content_fingerprint(df) -> str | None:
    """Fingerprint of the rows a query returns, computed by Spark in one aggregation : row count and sum of the
    64-bit hash of every row (the order of the rows does not matter).  ``None`` when it cannot be computed : the
    table is then copied as before."""
    try:
        row = df.selectExpr("count(*) AS n", "coalesce(sum(cast(xxhash64(*) AS decimal(38, 0))), 0) AS h").first()
        return f"{int(row['n'])}:{int(row['h'])}"
    except Exception as exc:        # an engine without xxhash64, a column type it cannot hash…
        LOGGER.warning("Empreinte du contenu indisponible (%s) : copie complète", type(exc).__name__)
        return None


def _log_has_fingerprint(conn, pg_schema: str) -> bool:
    """The ``content_hash`` column of the journal is created by the application at start-up : an application
    deployed before it leaves the job copy everything at every run, as it always did."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = %s AND table_name = 'erp_sync_log' "
                    "AND column_name = 'content_hash'", (pg_schema,))
        return cur.fetchone() is not None


def unchanged(conn, pg_schema: str, target: str, fingerprint: str | None) -> bool:
    """Does the mirror table already hold exactly this content ?  Same fingerprint as the last copy **and** the
    row count the fingerprint announces (a table emptied or reloaded by hand is copied again)."""
    from psycopg import sql
    if not fingerprint:
        return False
    with conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT content_hash FROM {}.erp_sync_log WHERE table_name = %s").format(sql.Identifier(pg_schema)), (target,))
        row = cur.fetchone()
        if row is None or row[0] != fingerprint:
            return False
        cur.execute(sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(pg_schema), sql.Identifier(target)))
        return int(cur.fetchone()[0]) == int(fingerprint.split(":")[0])


def publish(conn, spark, query: str, name: str, pg_schema: str, run_id: str, source: str, fingerprints: bool = False) -> int | None:
    """One fact table: DELETE + COPY in a single transaction, then the sync log.  With ``fingerprints`` (the journal
    of the application holds the column), a table whose source content did not move since the last copy is **left
    as it is** : only the time of the check is recorded.  Returns the rows written, ``None`` when nothing was."""
    from psycopg import sql
    columns = list(TABLES[name].column_names)
    target = f"erp_{name[4:]}"
    LOGGER.info("[%s] lecture (%s)", target, source)
    df = spark.sql(query)
    # columns the SQL does not produce are filled by the job (today : ``first_seen`` of the orders)
    missing = [c for c in columns if c not in df.columns]
    df = df.select(*[c for c in columns if c not in missing])
    started = dt.datetime.now(dt.timezone.utc)
    fingerprint = content_fingerprint(df) if fingerprints else None
    if fingerprints and unchanged(conn, pg_schema, target, fingerprint):
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {}.erp_sync_log SET synced_at = %s, run_id = %s WHERE table_name = %s").format(sql.Identifier(pg_schema)),
                        (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None), run_id, target))
        LOGGER.info("[%s] contenu inchangé (%s) : table laissée telle quelle", target, fingerprint)
        return None
    written = 0
    today = dt.date.today()
    with conn.transaction(), conn.cursor() as cur:
        previous: dict[str, dt.date | None] = {}
        if name == "fct_purchase_orders" and "first_seen" in missing:
            # the day a slot first appeared is carried over from the copy being replaced
            cur.execute(sql.SQL("SELECT order_id, first_seen FROM {}.{} WHERE first_seen IS NOT NULL")
                        .format(sql.Identifier(pg_schema), sql.Identifier(target)))
            previous = dict(cur.fetchall())
        cur.execute(sql.SQL("DELETE FROM {}.{}").format(sql.Identifier(pg_schema), sql.Identifier(target)))
        stmt = sql.SQL("COPY {}.{} ({}) FROM STDIN").format(sql.Identifier(pg_schema), sql.Identifier(target),
                                                            sql.SQL(", ").join(sql.Identifier(c) for c in columns))
        with cur.copy(stmt) as copy:
            for row in df.toLocalIterator():
                d = row.asDict()
                if "first_seen" in missing:
                    d["first_seen"] = carry_first_seen(previous, d.get("order_id", ""), today)
                copy.write_row(tuple(d.get(c) for c in columns))
                written += 1
                if written % LOG_EVERY == 0:
                    LOGGER.info("[%s] %d lignes…", target, written)
        cur.execute(sql.SQL(
            "INSERT INTO {}.erp_sync_log (table_name, row_count, synced_at, source, run_id) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (table_name) DO UPDATE SET row_count = EXCLUDED.row_count, synced_at = EXCLUDED.synced_at, "
            "source = EXCLUDED.source, run_id = EXCLUDED.run_id").format(sql.Identifier(pg_schema)),
            (target, written, dt.datetime.now(dt.timezone.utc).replace(tzinfo=None), source, run_id))
        if fingerprints:
            # the fingerprint announces the rows read for it : kept only when the copy wrote that many (the source
            # may have moved between the two reads ; the next run then copies again)
            keep = fingerprint if fingerprint and int(fingerprint.split(":")[0]) == written else None
            cur.execute(sql.SQL("UPDATE {}.erp_sync_log SET content_hash = %s WHERE table_name = %s").format(sql.Identifier(pg_schema)),
                        (keep, target))
    LOGGER.info("[%s] %d ligne(s) publiées en %.1f s", target, written, (dt.datetime.now(dt.timezone.utc) - started).total_seconds())
    return written


def run(args: argparse.Namespace) -> dict[str, int | None]:
    import psycopg
    tables = ErpTables(catalog=args.catalog, schema=args.schema, orders=args.orders_table, receipts=args.receipts_table,
                       consumption=args.consumption_table or "", desadv=args.desadv_table or "",
                       prices=args.prices_table or "", stock=args.stock_table or "",
                       stock_warehouses=tuple(w.strip() for w in (args.stock_warehouses or "").split(",") if w.strip()),
                       stock_history_days=int(args.stock_history_days))
    queries = fact_queries(tables)
    wanted = {t.strip() for t in args.tables.split(",") if t.strip()}
    if wanted:
        unknown = wanted - set(queries)
        if unknown:
            raise RuntimeError(f"Tables inconnues : {sorted(unknown)} ; connues : {sorted(queries)}")
        queries = {k: v for k, v in queries.items() if k in wanted}
    spark = _spark()
    _check_sources(spark, tables)
    tables = with_source_columns(tables, _columns_of(spark, tables.fqn(tables.orders)))
    if not tables.orders_hour:
        LOGGER.warning("La table %s n'a pas de colonne Heure_debut : heure de livraison laissée vide (mettre à jour la requête commandes_edi)", tables.orders)
    queries = {k: v for k, v in fact_queries(tables).items() if k in queries}
    info = conninfo(args.endpoint or None, args.branch or None, args.pg_database, args.pg_host or None, args.pg_user or None)
    results: dict[str, int | None] = {}
    with psycopg.connect(info, autocommit=False) as conn:
        _check_targets(conn, args.pg_schema, [f"erp_{n[4:]}" for n in queries])
        fingerprints = _log_has_fingerprint(conn, args.pg_schema)
        conn.commit()
        for name, query in queries.items():
            results[name] = publish(conn, spark, query, name, args.pg_schema, args.run_id, source_of(tables, name).replace("`", ""),
                                    fingerprints=fingerprints)
        if any(n is not None for n in results.values()):
            bump_data_version(conn, args.pg_schema)     # the application checks its tables again and reloads those that moved
        else:
            LOGGER.info("Aucune table modifiée : la version des données de l'application ne bouge pas")
    return results


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args()
    results = run(args)
    LOGGER.info("Synchronisation terminée : %s", results)
    # pas de sortie forcée ici : le noyau de la tâche traite une sortie explicite comme un échec, même avec le code 0


if __name__ == "__main__":
    main()
