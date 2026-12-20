"""Extract small calculation references from a report's static source files."""

import ast
import os
import re
from contextlib import contextmanager

from sqlglot import Tokenizer, TokenType
from sqlglot.errors import TokenError

from trellum.preview.analysis_document import parse_bounded_yaml
from trellum.report_config import validate_content_config
from trellum.repository_context import read_regular

_MANIFEST_BYTES = 16 * 1024
_PYTHON_BYTES = 32 * 1024
_SNIPPET_BYTES = 1600
_BAD_SOURCE = (OSError, ValueError, RecursionError, SyntaxError)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_ .-]{0,63}\Z")
_SENSITIVE = re.compile(
    r"(?i)(?<![^\W_])(?:api[_ -]?key|access[_ -]?key|auth[_ -]?token|password|passwd|secret|credentials?|bearer|private[_ -]?key)(?![^\W_])"
    r"|[a-z][a-z0-9+.-]*://|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]+"
)
_ARITHMETIC = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)
_SQL_START = {TokenType.SELECT, TokenType.WITH}
_SQL_STATEMENTS = {TokenType.INSERT, TokenType.UPDATE, TokenType.DELETE, TokenType.CREATE, TokenType.DROP}


@contextmanager
def directory(name, *, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(fd, filename, cap):
    text = read_regular(fd, filename, cap).decode('utf-8')
    if any(ord(char) < 32 and char not in '\t\r\n' for char in text):
        raise ValueError('Invalid source text.')
    return text


def manifest(fd, slug):
    text = _read(fd, 'report.yaml', _MANIFEST_BYTES)
    config = validate_content_config(parse_bounded_yaml(text, max_bytes=_MANIFEST_BYTES))
    if (config.get('slug') != slug or config.get('kind', 'report') != 'report'
            or config.get('hidden') or config.get('disabled')):
        raise ValueError('Unavailable report identity.')
    sources = config.get('data_sources')
    if isinstance(sources, list) and 0 < len(sources) <= 8 and all(
            isinstance(value, str) and _IDENTIFIER.fullmatch(value) and not _SENSITIVE.search(value)
            for value in sources):
        for number, line in enumerate(text.splitlines(), 1):
            if re.match(r'^data_sources\s*:', line):
                return number, 'data_sources: [' + ', '.join(sources) + ']'
    return None


def _sql(text):
    text = text.strip()
    if not text or len(text) > _SNIPPET_BYTES or '\x00' in text:
        return None
    try:
        if len(text.encode()) > _SNIPPET_BYTES:
            return None
        tokens = Tokenizer().tokenize(text)
    except (TokenError, UnicodeError):
        return None
    if not tokens or tokens[0].token_type not in _SQL_START:
        return None
    statements = {token.token_type for token in tokens}
    if (TokenType.FROM not in statements or statements & _SQL_STATEMENTS
            or any(token.token_type == TokenType.SEMICOLON for token in tokens[:-1])):
        return None
    # Keep original literals, parameter syntax and clause layout. Omit SQL
    # comments and reject connection strings, secret markers and opaque literals.
    pieces, end = [], tokens[0].start
    for token in tokens:
        gap = text[end:token.start]
        if gap and not gap.isspace():
            gap = '\n' if '\n' in gap else ' '
        literal = text[token.start:token.end + 1]
        if token.token_type == TokenType.STRING and len(token.text) > 48:
            return None
        pieces.extend((gap, literal))
        end = token.end + 1
    cleaned = ''.join(pieces)
    if cleaned and not _SENSITIVE.search(cleaned):
        return cleaned
    return None


def _target(node):
    if isinstance(node, ast.Name) and _IDENTIFIER.fullmatch(node.id):
        return True
    return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
            and _target(node.value) and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str) and _IDENTIFIER.fullmatch(node.slice.value))


def _operand(node, depth):
    if depth > 8:
        return False
    if isinstance(node, ast.BinOp):
        return (isinstance(node.op, _ARITHMETIC) and _operand(node.left, depth + 1)
                and _operand(node.right, depth + 1))
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, (ast.UAdd, ast.USub)) and _operand(node.operand, depth + 1)
    if isinstance(node, ast.Constant):
        return type(node.value) in (float, int)
    return _target(node)


def _assignment(node):
    if isinstance(node, ast.AnnAssign):
        return node.target, node.value
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        return node.targets[0], node.value
    return None, None


def calculations(fd, filename):
    """Yield the name, original line and minimal expression for static assignments."""
    try:
        tree = ast.parse(_read(fd, filename, _PYTHON_BYTES))
    except _BAD_SOURCE:
        return
    sql = filename == 'queries.py'
    for node in tree.body if sql else ast.walk(tree):
        target, value = _assignment(node)
        if target is None:
            continue
        if sql:
            if (isinstance(target, ast.Name) and not _SENSITIVE.search(target.id)
                    and isinstance(value, ast.Constant) and isinstance(value.value, str)):
                statement = _sql(value.value)
                if statement:
                    yield target.id, node.lineno, statement
        elif isinstance(value, ast.BinOp) and _target(target) and _operand(value, 0):
            lhs = ast.unparse(target)
            expression = f'{lhs} = {ast.unparse(value)}'
            if len(expression.encode()) <= _SNIPPET_BYTES and not _SENSITIVE.search(expression):
                yield lhs, node.lineno, expression
