"""Restricted dialect policy. Parsing does not establish a read-only identity."""
from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope, traverse_scope

from trellum.data.assistant_query import _NODES, _TYPES, _UNITS, QueryRejected

# Vertica's supported subset uses ANSI/PostgreSQL syntax; SQLGlot has no Vertica
# dialect. No PostgreSQL-specific anonymous functions are admitted for it.
DIALECTS = dict(mysql='mysql', vertica='postgres', clickhouse='clickhouse',
                sqlserver='tsql', redshift='redshift', trino='trino',
                databricks='databricks', snowflake='snowflake', bigquery='bigquery',
                sqlite='sqlite', duckdb='duckdb')
FUNCTIONS = frozenset('''Count Sum Avg Min Max Abs Round Ceil Floor Sqrt Pow Sign
Coalesce Nullif Greatest Least Lower Upper Length Trim LTrim RTrim Substring
Replace Concat ConcatWs Left Right StrPosition Extract CurrentDate CurrentTimestamp
RowNumber Rank DenseRank PercentRank CumeDist Ntile Lag Lead FirstValue LastValue
NthValue DateTrunc TimestampTrunc TimeToStr Stddev StddevPop StddevSamp Variance VariancePop VarianceSamp'''.split())
SYSTEM_SCHEMAS = {'information_schema', 'pg_catalog', 'v_catalog', 'v_monitor',
                  'v_internal', 'sys', 'mysql', 'performance_schema', 'system'}


def parse(engine, sql):
    try:
        if not isinstance(sql, str) or not sql or len(sql.encode()) > 16384:
            raise ValueError
        statements = sqlglot.parse(sql, read=DIALECTS[engine], error_level=sqlglot.ErrorLevel.RAISE)
        if len(statements) != 1 or statements[0] is None:
            raise ValueError
        tree = normalize_identifiers(statements[0], dialect=DIALECTS[engine])
        pending = [(tree, 0)]
        count = 0
        while pending:
            node, depth = pending.pop()
            count += 1
            if count > 2000 or depth > 50:
                raise ValueError
            pending.extend((child, depth + 1) for child in node.iter_expressions())
        return tree
    except Exception:
        raise QueryRejected('Query syntax or complexity is unsupported.') from None


def relation_key(engine, table):
    if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
        raise ValueError
    parts = tuple(p.name for p in table.parts)
    if not 2 <= len(parts) <= (3 if engine in {'trino', 'bigquery', 'snowflake', 'databricks', 'sqlserver', 'duckdb'} else 2):
        raise ValueError
    if any(not p or '\x00' in p or len(p.encode()) > 256 for p in parts):
        raise ValueError
    if any(p.lower() in SYSTEM_SCHEMAS or p.lower().startswith(('sqlite_', 'pg_')) for p in parts[:-1]):
        raise ValueError
    if engine == 'sqlite' and parts[0].lower() != 'main':
        raise ValueError
    # Embedded identifiers are case insensitive even when quoted.
    return tuple(p.casefold() for p in parts) if engine in {'sqlite', 'duckdb'} else parts


def relation_grants(engine, relations):
    if relations == ['*']:
        return None
    if not isinstance(relations, list) or not 1 <= len(relations) <= 100:
        raise QueryRejected('Explicit qualified relation grants are required.')
    try:
        allowed = set()
        for relation in relations:
            tree = parse(engine, 'SELECT * FROM ' + relation)
            table = tree.args['from_'].this
            if (not isinstance(tree, exp.Select) or len(tree.expressions) != 1
                    or type(tree.expressions[0]) is not exp.Star
                    or set(k for k, v in tree.args.items() if v) != {'expressions', 'from_'}
                    or set(table.args) - {'this', 'db', 'catalog'}):
                raise ValueError
            allowed.add(relation_key(engine, table))
        return allowed
    except Exception:
        raise QueryRejected('Explicit qualified relation grants are required.') from None


def validate(engine, sql, relations):
    allowed = relation_grants(engine, relations)
    tree = parse(engine, sql)
    try:
        if type(tree) not in (exp.Select, exp.Union, exp.Intersect, exp.Except):
            raise ValueError
        for node in tree.walk():
            name = type(node).__name__
            if name not in _NODES and name not in FUNCTIONS:
                raise ValueError
            if isinstance(node, exp.With) and node.args.get('recursive'):
                raise ValueError
            if isinstance(node, exp.Select) and not node.expressions:
                raise ValueError
            if isinstance(node, exp.DataType) and (node.this.name not in _TYPES or node.args.get('kind')):
                raise ValueError
            if isinstance(node, exp.Var) and node.name.lower() not in _UNITS:
                raise ValueError
            if isinstance(node, exp.Identifier) and ('\x00' in node.name or len(node.name.encode()) > 256):
                raise ValueError
            if isinstance(node, exp.Table) and (not isinstance(node.this, exp.Identifier)
                    or set(node.args) - {'this', 'db', 'catalog', 'alias'}):
                raise ValueError
            if (engine == 'vertica' and isinstance(node, exp.Ordered)
                    and bool(node.args.get('desc')) != bool(node.args.get('nulls_first'))):
                raise QueryRejected(
                    'Vertica does not support NULLS FIRST or NULLS LAST in ORDER BY; '
                    'use CASE WHEN expr IS NULL THEN 1 ELSE 0 END before the sort column instead.'
                )
        seen = set()
        referenced = set()
        for scope in traverse_scope(tree):
            for _, (node, source) in scope.selected_sources.items():
                if isinstance(source, Scope):
                    seen.add(id(node))
                    continue
                key = relation_key(engine, source)
                if allowed is not None and key not in allowed:
                    raise ValueError
                referenced.add(key)
                seen.add(id(source))
        if len(referenced) > 100 or any(id(t) not in seen for t in tree.find_all(exp.Table)):
            raise ValueError
        return tree.sql(dialect=DIALECTS[engine], identify=True, comments=False,
                        unsupported_level=sqlglot.ErrorLevel.RAISE)
    except QueryRejected:
        raise
    except Exception:
        raise QueryRejected('Query uses an unsupported operation or relation.') from None


def referenced_relations(engine, sql):
    """Return normalized qualified physical relation keys after policy validation."""
    validate(engine, sql, ['*'])
    result = set()
    for scope in traverse_scope(parse(engine, sql)):
        for _, (_, source) in scope.selected_sources.items():
            if not isinstance(source, Scope):
                result.add(relation_key(engine, source))
    return result
