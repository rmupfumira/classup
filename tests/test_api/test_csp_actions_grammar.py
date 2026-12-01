"""Every data-on* handler must parse under the csp-actions.js grammar
(audit F-25), and every bare function it calls must be a page global.

A Python port of the parser in app/static/js/csp-actions.js. If this test
fails after adding a handler, either simplify the handler to a call of a
global function, or move the logic into a <script nonce=...> block.
"""
import glob
import html
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ATTR = re.compile(r"data-on(click|change|submit|input|keydown|keyup)=([\"'])")


def _files():
    return [str(p) for p in (ROOT / "app" / "templates").rglob("*.html")] + [
        str(p) for p in (ROOT / "app" / "static" / "js").glob("*.js")
    ]


def scan(text):
    out = []
    for m in ATTR.finditer(text):
        q = m.group(2)
        i = m.end()
        start = i
        depth = 0
        while i < len(text):
            if text.startswith('{{', i):
                j = text.index('}}', i) + 2; i = j; continue
            if text.startswith('{%', i):
                j = text.index('%}', i) + 2; i = j; continue
            if text.startswith('${', i):
                # template literal expr: find matching brace
                d = 0; j = i + 1
                while j < len(text):
                    if text[j] == '{': d += 1
                    elif text[j] == '}':
                        d -= 1
                        if d == 0: break
                    j += 1
                i = j + 1; continue
            if text[i] == q:
                break
            i += 1
        out.append((m.start(), m.group(1), q, text[start:i], i))
    return out

def tokenize(src):
    toks = []; i = 0
    while i < len(src):
        c = src[i]
        if c.isspace(): i += 1; continue
        if c in '"\'`':
            j = i + 1; out = ''
            while j < len(src) and src[j] != c:
                if src[j] == '\\': j += 2; out += '?'; continue
                if c == '`' and src[j] == '$' and src[j+1:j+2] == '{': raise SyntaxError('template literal')
                out += src[j]; j += 1
            if j >= len(src): raise SyntaxError('unterminated string')
            toks.append(('str', out)); i = j + 1; continue
        m = re.match(r'\d+(\.\d+)?', src[i:])
        if m: toks.append(('num', m.group())); i += len(m.group()); continue
        m = re.match(r'[A-Za-z_$][\w$]*', src[i:])
        if m: toks.append(('id', m.group())); i += len(m.group()); continue
        for op in ('===', '!==', '&&', '||', '==', '!=', '?.'):
            if src.startswith(op, i): toks.append(('op', op)); i += len(op); break
        else:
            if c in '.,()[]{}:;=+-!': toks.append(('op', c)); i += 1; continue
            raise SyntaxError('unexpected char %r' % c)
    return toks

class P:
    def __init__(s, toks): s.t = toks; s.p = 0; s.calls = []
    def peek(s, v): return s.p < len(s.t) and s.t[s.p][0] == 'op' and s.t[s.p][1] == v
    def eat(s, v):
        if not s.peek(v): raise SyntaxError('expected %s at %d' % (v, s.p))
        s.p += 1
    def program(s):
        while s.p < len(s.t):
            if s.peek(';'): s.p += 1; continue
            s.statement()
            if s.p < len(s.t): s.eat(';')
    def statement(s):
        if s.t[s.p] == ('id', 'return'):
            s.p += 1
            if s.p < len(s.t) and s.t[s.p] == ('id', 'false'): s.p += 1; return
            if s.p >= len(s.t) or s.peek(';'): return
            s.expr(); return
        if s.t[s.p] == ('id', 'if'):
            s.p += 1; s.eat('('); s.expr(); s.eat(')'); s.statement(); return
        left = s.expr()
        if s.peek('='):
            s.p += 1
            if left != 'member': raise SyntaxError('assign to non-member')
            s.expr()
    def expr(s): return s.logical()
    def logical(s):
        l = s.equality()
        while s.peek('&&') or s.peek('||'): s.p += 1; s.equality(); l = 'x'
        return l
    def equality(s):
        l = s.additive()
        while any(s.peek(o) for o in ('===', '!==', '==', '!=')): s.p += 1; s.additive(); l = 'x'
        return l
    def additive(s):
        l = s.unary()
        while s.peek('+'): s.p += 1; s.unary(); l = 'x'
        return l
    def unary(s):
        if s.peek('!') or s.peek('-'): s.p += 1; s.unary(); return 'x'
        return s.postfix()
    def postfix(s):
        kind, val = s.primary()
        node = kind
        first_id = val if kind == 'id' else None
        while True:
            if s.peek('.') or s.peek('?.'):
                opt = s.t[s.p][1] == '?.'; s.p += 1
                if opt and s.peek('('): s.call(); node = 'call'; first_id = None; continue
                if s.p >= len(s.t) or s.t[s.p][0] != 'id': raise SyntaxError('prop name')
                s.p += 1; node = 'member'; first_id = None
            elif s.peek('['):
                s.p += 1; s.expr(); s.eat(']'); node = 'member'; first_id = None
            elif s.peek('('):
                if first_id: s.calls.append(first_id)
                s.call(); node = 'call'; first_id = None
            else: break
        if node == 'id' and val not in ('this', 'event', 'document', 'window', 'location', 'history', 'ClassUp', 'Z9'):
            s.calls.append('READ:' + val)
        return node
    def call(s):
        s.eat('(')
        while not s.peek(')'):
            s.expr()
            if not s.peek(')'): s.eat(',')
        s.eat(')')
    def primary(s):
        if s.p >= len(s.t): raise SyntaxError('unexpected end')
        k, v = s.t[s.p]; s.p += 1
        if k in ('str', 'num'): return ('lit', v)
        if k == 'id':
            if v in ('true', 'false', 'null', 'undefined'): return ('lit', v)
            return ('id', v)
        if v == '(':
            s.expr(); s.eat(')'); return ('x', None)
        if v == '[':
            while not s.peek(']'):
                s.expr()
                if not s.peek(']'): s.eat(',')
            s.eat(']'); return ('lit', None)
        if v == '{':
            while not s.peek('}'):
                if s.t[s.p][0] not in ('str', 'id', 'num'): raise SyntaxError('obj key')
                s.p += 1; s.eat(':'); s.expr()
                if not s.peek('}'): s.eat(',')
            s.eat('}'); return ('lit', None)
        raise SyntaxError('unexpected %r' % v)

def subst(body):
    body = re.sub(r'\{\{.*?\}\}', 'Z9', body, flags=re.S)
    # ${...} with nesting
    out = ''; i = 0
    while i < len(body):
        if body.startswith('${', i):
            d = 0; j = i + 1
            while j < len(body):
                if body[j] == '{': d += 1
                elif body[j] == '}':
                    d -= 1
                    if d == 0: break
                j += 1
            out += 'Z9'; i = j + 1; continue
        out += body[i]; i += 1
    body = re.sub(r'\{%.*?%\}', '', out, flags=re.S)
    # HTML entity decode (attribute values)
    return html.unescape(body)

SAFE = {'parseInt', 'parseFloat', 'isNaN', 'Number', 'String', 'Boolean', 'JSON', 'Math', 'Z9'}

def defined_names():
    names = set()
    for f in _files():
        t = open(f, encoding='utf-8').read()
        names |= set(re.findall(r'(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(', t))
        names |= set(re.findall(r'window\.([A-Za-z_$][\w$]*)\s*=', t))
        names |= set(re.findall(r'^\s*var\s+([A-Za-z_$][\w$]*)\s*=', t, re.M))
    return names



def test_all_declared_handlers_parse_and_resolve():
    defs = defined_names()
    problems = []
    count = 0
    for f in _files():
        text = open(f, encoding="utf-8").read()
        for pos, ev, q, body, end in scan(text):
            count += 1
            line = text.count(chr(10), 0, pos) + 1
            src = subst(body)
            try:
                pr = P(tokenize(src))
                pr.program()
            except SyntaxError as e:
                problems.append(f"{f}:{line} parse error {e}: {body[:80]}")
                continue
            for c in pr.calls:
                name = c[5:] if c.startswith("READ:") else c
                if name in SAFE:
                    continue
                if c.startswith("READ:") or name not in defs:
                    problems.append(f"{f}:{line} unknown global {name}")
    assert count > 300
    assert problems == []
