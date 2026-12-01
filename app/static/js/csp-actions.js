/**
 * Declarative event handlers that work under a strict CSP (audit F-25).
 *
 * The Content-Security-Policy has no 'unsafe-inline', so the browser no
 * longer runs inline handler attributes (the onclick attribute). Templates write
 * the same thing as a data attribute instead:
 *
 *     <button data-onclick="openEditModal('{{ id }}')">
 *     <select data-onchange="this.form.submit()">
 *     <form data-onsubmit="saveRules(event)">
 *
 * One capture-phase listener per event type on document finds the element
 * (and its ancestors, innermost first) carrying data-on<type> and runs the
 * expression with a small interpreter. No eval, no new Function.
 *
 * Supported: function calls with literal args (strings, numbers, true /
 * false / null, JSON objects and arrays), `this` (the element), `event`,
 * member chains (this.closest('tr').remove(), document.getElementById('x')
 * .close()), property assignment (el.value = 7), `+`, `!`, `a && b()`,
 * several statements separated by `;`, and `return false`
 * (= event.preventDefault()).
 *
 * Bare names resolve to the page's own global functions only (function
 * declarations / window.x); browser built-ins such as fetch, eval or
 * setTimeout cannot be reached, and dangerous members (innerHTML,
 * constructor, cookie, ...) are refused.
 */
(function () {
    'use strict';

    const EVENTS = ['click', 'change', 'submit', 'input', 'keydown', 'keyup'];

    const BLOCKED_MEMBERS = new Set([
        'constructor', '__proto__', 'prototype', '__defineGetter__', '__defineSetter__',
        '__lookupGetter__', '__lookupSetter__',
        'innerHTML', 'outerHTML', 'insertAdjacentHTML', 'srcdoc', 'setHTMLUnsafe',
        'ownerDocument', 'defaultView', 'cookie', 'domain',
        'eval', 'Function', 'setTimeout', 'setInterval', 'requestAnimationFrame',
        'write', 'writeln', 'open', 'fetch', 'postMessage', 'importScripts',
        'createElement', 'createElementNS', 'createRange', 'appendChild', 'append', 'prepend',
        'insertBefore', 'replaceChild', 'replaceWith', 'before', 'after',
        'setAttribute', 'setAttributeNS', 'execCommand', 'attachShadow',
        'localStorage', 'sessionStorage', 'indexedDB', 'opener', 'parent', 'top', 'frames',
        'self', 'globalThis', 'XMLHttpRequest', 'WebSocket', 'Worker', 'sendBeacon',
        'assign', 'replace', 'bind', 'call', 'apply',
    ]);

    // Built-in names a handler may use directly.
    const SAFE_GLOBALS = {
        document, window, location, history, JSON, Math, Number, String, Boolean,
        parseInt, parseFloat, isNaN,
    };

    // ---------------------------------------------------------------- lexer
    function tokenize(src) {
        const tokens = [];
        let i = 0;
        while (i < src.length) {
            const c = src[i];
            if (/\s/.test(c)) { i++; continue; }
            if (c === '"' || c === "'" || c === '`') {
                let j = i + 1, out = '';
                while (j < src.length && src[j] !== c) {
                    if (src[j] === '\\' && j + 1 < src.length) {
                        const n = src[j + 1];
                        if (n === 'n') out += '\n';
                        else if (n === 't') out += '\t';
                        else if (n === 'r') out += '\r';
                        else if (n === 'u' && /^[0-9a-fA-F]{4}$/.test(src.substr(j + 2, 4))) {
                            out += String.fromCharCode(parseInt(src.substr(j + 2, 4), 16));
                            j += 4;
                        } else out += n;
                        j += 2;
                        continue;
                    }
                    if (c === '`' && src[j] === '$' && src[j + 1] === '{') {
                        throw new SyntaxError('template literals are not supported');
                    }
                    out += src[j++];
                }
                if (j >= src.length) throw new SyntaxError('unterminated string');
                tokens.push({ t: 'str', v: out });
                i = j + 1;
                continue;
            }
            const num = /^\d+(\.\d+)?/.exec(src.slice(i));
            if (num) { tokens.push({ t: 'num', v: parseFloat(num[0]) }); i += num[0].length; continue; }
            const id = /^[A-Za-z_$][\w$]*/.exec(src.slice(i));
            if (id) { tokens.push({ t: 'id', v: id[0] }); i += id[0].length; continue; }
            const two = src.substr(i, 3) === '===' || src.substr(i, 3) === '!==' ? src.substr(i, 3)
                : (['&&', '||', '==', '!=', '?.'].includes(src.substr(i, 2)) ? src.substr(i, 2) : null);
            if (two) { tokens.push({ t: 'op', v: two }); i += two.length; continue; }
            if ('.,()[]{}:;=+-!'.includes(c)) { tokens.push({ t: 'op', v: c }); i++; continue; }
            throw new SyntaxError('unexpected character ' + c);
        }
        return tokens;
    }

    // --------------------------------------------------------------- parser
    function parse(src) {
        const toks = tokenize(src);
        let p = 0;
        const peek = (v) => toks[p] && toks[p].t === 'op' && toks[p].v === v;
        const eat = (v) => { if (!peek(v)) throw new SyntaxError('expected ' + v); p++; };

        function program() {
            const stmts = [];
            while (p < toks.length) {
                if (peek(';')) { p++; continue; }
                stmts.push(statement());
                if (p < toks.length) eat(';');
            }
            return stmts;
        }
        function statement() {
            if (toks[p].t === 'id' && toks[p].v === 'return') {
                p++;
                if (toks[p] && toks[p].t === 'id' && toks[p].v === 'false') { p++; return { k: 'retfalse' }; }
                if (!toks[p] || peek(';')) return { k: 'noop' };
                return { k: 'expr', e: expr() };
            }
            if (toks[p].t === 'id' && toks[p].v === 'if') {
                p++; eat('(');
                const test = expr();
                eat(')');
                return { k: 'if', test, then: statement() };
            }
            const left = expr();
            if (peek('=')) {
                p++;
                if (left.k !== 'member') throw new SyntaxError('can only assign to a property');
                return { k: 'assign', target: left, value: expr() };
            }
            return { k: 'expr', e: left };
        }
        function expr() { return logical(); }
        function logical() {
            let left = equality();
            while (peek('&&') || peek('||')) {
                const op = toks[p++].v;
                left = { k: 'logic', op, left, right: equality() };
            }
            return left;
        }
        function equality() {
            let left = additive();
            while (peek('===') || peek('!==') || peek('==') || peek('!=')) {
                const op = toks[p++].v;
                left = { k: 'cmp', op, left, right: additive() };
            }
            return left;
        }
        function additive() {
            let left = unary();
            while (peek('+')) { p++; left = { k: 'add', left, right: unary() }; }
            return left;
        }
        function unary() {
            if (peek('!')) { p++; return { k: 'not', e: unary() }; }
            if (peek('-')) { p++; return { k: 'neg', e: unary() }; }
            return postfix();
        }
        function postfix() {
            let node = primary();
            for (;;) {
                if (peek('.') || peek('?.')) {
                    const optional = toks[p].v === '?.';
                    p++;
                    if (optional && peek('(')) { node = call(node, true); continue; }
                    const name = toks[p++];
                    if (!name || name.t !== 'id') throw new SyntaxError('expected property name');
                    node = { k: 'member', obj: node, name: name.v, optional };
                } else if (peek('[')) {
                    p++;
                    const prop = expr();
                    eat(']');
                    node = { k: 'member', obj: node, prop };
                } else if (peek('(')) {
                    node = call(node, false);
                } else break;
            }
            return node;
        }
        function call(callee, optional) {
            eat('(');
            const args = [];
            while (!peek(')')) {
                args.push(expr());
                if (!peek(')')) eat(',');
            }
            eat(')');
            return { k: 'call', callee, args, optional };
        }
        function primary() {
            const tk = toks[p++];
            if (!tk) throw new SyntaxError('unexpected end');
            if (tk.t === 'str' || tk.t === 'num') return { k: 'lit', v: tk.v };
            if (tk.t === 'id') {
                if (tk.v === 'true') return { k: 'lit', v: true };
                if (tk.v === 'false') return { k: 'lit', v: false };
                if (tk.v === 'null') return { k: 'lit', v: null };
                if (tk.v === 'undefined') return { k: 'lit', v: undefined };
                return { k: 'id', v: tk.v };
            }
            if (tk.v === '(') { const e = expr(); eat(')'); return e; }
            if (tk.v === '[') {
                const items = [];
                while (!peek(']')) { items.push(expr()); if (!peek(']')) eat(','); }
                eat(']');
                return { k: 'arr', items };
            }
            if (tk.v === '{') {
                const props = [];
                while (!peek('}')) {
                    const key = toks[p++];
                    if (!key || (key.t !== 'str' && key.t !== 'id' && key.t !== 'num')) throw new SyntaxError('bad object key');
                    eat(':');
                    props.push([String(key.v), expr()]);
                    if (!peek('}')) eat(',');
                }
                eat('}');
                return { k: 'obj', props };
            }
            throw new SyntaxError('unexpected ' + tk.v);
        }
        return program();
    }

    // ------------------------------------------------------------ evaluator
    function isNative(fn) {
        try { return /\[native code\]\s*\}\s*$/.test(Function.prototype.toString.call(fn)); }
        catch (e) { return true; }
    }

    function memberName(node, ctx) {
        const name = node.name !== undefined ? node.name : evaluate(node.prop, ctx);
        if (typeof name !== 'string' && typeof name !== 'number') throw new Error('bad member');
        if (BLOCKED_MEMBERS.has(String(name))) throw new Error('member not allowed: ' + name);
        return name;
    }

    function resolveId(name, ctx) {
        if (name === 'this') return ctx.el;
        if (name === 'event') return ctx.event;
        if (Object.prototype.hasOwnProperty.call(SAFE_GLOBALS, name)) return SAFE_GLOBALS[name];
        if (name === 'ClassUp') return window.ClassUp;
        const v = window[name];
        if (typeof v === 'function' && !isNative(v)) return v;
        throw new Error('unknown or disallowed name: ' + name);
    }

    function evaluate(node, ctx) {
        switch (node.k) {
            case 'lit': return node.v;
            case 'id': return resolveId(node.v, ctx);
            case 'arr': return node.items.map((n) => evaluate(n, ctx));
            case 'obj': {
                const o = {};
                for (const [k, v] of node.props) {
                    if (BLOCKED_MEMBERS.has(k)) throw new Error('key not allowed');
                    o[k] = evaluate(v, ctx);
                }
                return o;
            }
            case 'not': return !evaluate(node.e, ctx);
            case 'neg': return -evaluate(node.e, ctx);
            case 'add': return evaluate(node.left, ctx) + evaluate(node.right, ctx);
            case 'logic': {
                const l = evaluate(node.left, ctx);
                if (node.op === '&&') return l && evaluate(node.right, ctx);
                return l || evaluate(node.right, ctx);
            }
            case 'cmp': {
                const l = evaluate(node.left, ctx), r = evaluate(node.right, ctx);
                if (node.op === '===') return l === r;
                if (node.op === '!==') return l !== r;
                // eslint-disable-next-line eqeqeq
                if (node.op === '==') return l == r;
                // eslint-disable-next-line eqeqeq
                return l != r;
            }
            case 'member': {
                const obj = evaluate(node.obj, ctx);
                if (obj == null) {
                    if (node.optional) return undefined;
                    throw new TypeError('cannot read ' + (node.name || '[]') + ' of ' + obj);
                }
                return obj[memberName(node, ctx)];
            }
            case 'call': {
                let fn, thisArg;
                if (node.callee.k === 'member') {
                    thisArg = evaluate(node.callee.obj, ctx);
                    if (thisArg == null) {
                        if (node.callee.optional) return undefined;
                        throw new TypeError('cannot call a method of ' + thisArg);
                    }
                    const name = memberName(node.callee, ctx);
                    fn = thisArg[name];
                    // event.stopPropagation() keeps the inline-handler
                    // meaning: stop above this element, not before the
                    // target's own listeners (we run in the capture phase).
                    if (thisArg === ctx.event && name === 'stopPropagation') {
                        ctx.stop = true;
                        ctx.el.addEventListener(ctx.event.type, (e) => e.stopPropagation(), { once: true });
                        return undefined;
                    }
                } else {
                    fn = evaluate(node.callee, ctx);
                    thisArg = undefined;
                }
                if (fn == null && node.optional) return undefined;
                if (typeof fn !== 'function') throw new TypeError('not a function');
                if (fn === Function || fn === window.eval) throw new Error('not allowed');
                const args = node.args.map((a) => evaluate(a, ctx));
                return fn.apply(thisArg, args);
            }
            default: throw new Error('bad node');
        }
    }

    function run(stmts, ctx) {
        for (const s of stmts) {
            if (s.k === 'retfalse') { ctx.event.preventDefault(); return; }
            if (s.k === 'noop') return;
            if (s.k === 'if') {
                if (evaluate(s.test, ctx)) run([s.then], ctx);
                continue;
            }
            if (s.k === 'assign') {
                const obj = evaluate(s.target.obj, ctx);
                obj[memberName(s.target, ctx)] = evaluate(s.value, ctx);
                continue;
            }
            const result = evaluate(s.e, ctx);
            // A handler whose last call returns false cancels the default,
            // as an inline handler's return value would.
            if (result === false && s === stmts[stmts.length - 1] && ctx.returns) ctx.event.preventDefault();
        }
    }

    const cache = new Map();
    function compile(src) {
        let entry = cache.get(src);
        if (!entry) {
            try { entry = { ok: true, ast: parse(src) }; }
            catch (e) { entry = { ok: false, error: e }; }
            cache.set(src, entry);
        }
        return entry;
    }

    function dispatch(event) {
        const attr = 'data-on' + event.type;
        let el = event.target && event.target.nodeType === 1 ? event.target : event.target && event.target.parentElement;
        while (el && el !== document) {
            if (el.hasAttribute && el.hasAttribute(attr)) {
                if (el.disabled && event.type === 'click') { el = el.parentElement; continue; }
                const src = el.getAttribute(attr);
                const compiled = compile(src);
                if (!compiled.ok) {
                    console.error('[csp-actions] cannot parse', attr, src, compiled.error);
                } else {
                    const ctx = { el, event, stop: false, returns: false };
                    try { run(compiled.ast, ctx); }
                    catch (e) { console.error('[csp-actions] handler failed', attr, src, e); }
                    if (ctx.stop) return;
                }
            }
            el = el.parentElement;
        }
    }

    for (const type of EVENTS) document.addEventListener(type, dispatch, true);

    // Exposed for tests and for code that needs to run a declared action.
    window.ClassUpActions = { parse, compile };
})();
