(arg) => {
  // Builds a compact accessibility-style outline of the visible page and registers
  // element references in window.__ata (no DOM mutation). Refs are stable for an
  // element across snapshots within the same document.
  const opts = arg || {};
  const maxChars = opts.maxChars || 24000;
  const filter = (opts.contains || '').toLowerCase().trim();
  const viewportOnly = !!opts.viewportOnly;
  const testIdAttrs = opts.testIdAttributes || ['data-testid', 'data-test', 'data-qa', 'data-cy', 'data-test-id'];
  const maxNodes = opts.maxNodes || 25000;
  const doc = document;
  const W = window;
  const store = W.__ata = W.__ata || {};
  if (!store.refs) store.refs = new Map();
  if (!store.elToRef) store.elToRef = new WeakMap();
  for (const [ref, el] of store.refs) { if (!el || !el.isConnected) store.refs.delete(ref); }
  let counter = Math.max(opts.base || 0, store.counter || 0);
  const newRefs = {};
  const lines = [];
  let visited = 0;

  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'META', 'LINK', 'HEAD', 'TITLE', 'BASE']);
  const INLINE = new Set(['SPAN', 'B', 'STRONG', 'EM', 'I', 'SMALL', 'ABBR', 'CODE', 'TIME', 'SUP', 'SUB', 'MARK', 'U', 'S', 'Q', 'CITE', 'KBD', 'VAR', 'FONT', 'BDI', 'BDO', 'DATA', 'LABEL', 'BR', 'WBR']);
  const INPUT_ROLES = { button: 'button', submit: 'button', reset: 'button', image: 'button', file: 'button', checkbox: 'checkbox', radio: 'radio', range: 'slider', number: 'spinbutton', search: 'searchbox' };
  const INTERACTIVE = new Set(['button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio', 'combobox', 'listbox', 'option', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'tab', 'switch', 'slider', 'spinbutton', 'treeitem', 'clickable', 'gridcell']);
  const STRUCTURAL = new Set(['banner', 'contentinfo', 'navigation', 'main', 'complementary', 'form', 'region', 'search', 'dialog', 'alertdialog', 'alert', 'status', 'log', 'marquee', 'timer', 'table', 'grid', 'treegrid', 'row', 'rowgroup', 'cell', 'columnheader', 'rowheader', 'list', 'listitem', 'menu', 'menubar', 'tablist', 'tabpanel', 'tree', 'group', 'radiogroup', 'toolbar', 'heading', 'img', 'figure', 'article', 'progressbar', 'meter', 'tooltip', 'feed', 'note', 'definition', 'term']);
  const LEAF = new Set(['button', 'link', 'option', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'checkbox', 'radio', 'switch', 'textbox', 'searchbox', 'combobox', 'slider', 'spinbutton', 'heading', 'img', 'progressbar', 'meter']);
  const NAME_FROM_CONTENT = new Set(['button', 'link', 'heading', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'option', 'cell', 'gridcell', 'columnheader', 'rowheader', 'treeitem', 'checkbox', 'radio', 'switch', 'clickable', 'tooltip']);

  const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
  const q = (s, n) => { s = norm(s); if (s.length > n) s = s.slice(0, n - 3) + '...'; return JSON.stringify(s); };
  const textOf = (el) => norm(el.innerText !== undefined ? el.innerText : el.textContent);
  const attr = (el, n) => el.getAttribute(n);

  function byIds(el, ids) {
    const root = el.getRootNode ? el.getRootNode() : doc;
    return norm(ids.split(/\s+/).map((id) => {
      const n = (root.getElementById ? root.getElementById(id) : null) || doc.getElementById(id);
      return n ? textOf(n) : '';
    }).join(' '));
  }

  function labelText(label) {
    const clone = label.cloneNode(true);
    clone.querySelectorAll('input,select,textarea,button').forEach((n) => n.remove());
    return norm(clone.textContent);
  }

  function roleOf(el) {
    const explicit = (attr(el, 'role') || '').trim().split(/\s+/)[0];
    if (explicit === 'presentation' || explicit === 'none') return '';
    if (explicit) return explicit;
    const tag = el.tagName;
    switch (tag) {
      case 'A': case 'AREA': return el.hasAttribute('href') ? 'link' : '';
      case 'BUTTON': case 'SUMMARY': return 'button';
      case 'INPUT': {
        const t = (attr(el, 'type') || 'text').toLowerCase();
        if (t === 'hidden') return '';
        if (el.hasAttribute('list') && ['text', 'search', 'email', 'tel', 'url'].includes(t)) return 'combobox';
        return INPUT_ROLES[t] || 'textbox';
      }
      case 'SELECT': return (el.multiple || el.size > 1) ? 'listbox' : 'combobox';
      case 'TEXTAREA': return 'textbox';
      case 'OPTION': return 'option';
      case 'IMG': return attr(el, 'alt') === '' ? '' : 'img';
      case 'H1': case 'H2': case 'H3': case 'H4': case 'H5': case 'H6': return 'heading';
      case 'UL': case 'OL': return 'list';
      case 'LI': return 'listitem';
      case 'TABLE': return 'table';
      case 'TR': return 'row';
      case 'TD': return 'cell';
      case 'TH': return attr(el, 'scope') === 'row' ? 'rowheader' : 'columnheader';
      case 'DIALOG': return 'dialog';
      case 'NAV': return 'navigation';
      case 'MAIN': return 'main';
      case 'ASIDE': return 'complementary';
      case 'HEADER': return el.closest('article,section,main,aside,nav') ? '' : 'banner';
      case 'FOOTER': return el.closest('article,section,main,aside,nav') ? '' : 'contentinfo';
      case 'FORM': return (attr(el, 'aria-label') || attr(el, 'aria-labelledby') || attr(el, 'name')) ? 'form' : '';
      case 'SECTION': return (attr(el, 'aria-label') || attr(el, 'aria-labelledby')) ? 'region' : '';
      case 'FIELDSET': case 'DETAILS': return 'group';
      case 'PROGRESS': return 'progressbar';
      case 'METER': return 'meter';
      default: break;
    }
    if (el.isContentEditable && el.hasAttribute('contenteditable')) return 'textbox';
    return '';
  }

  function nameOf(el, role) {
    const lb = attr(el, 'aria-labelledby');
    if (lb) { const t = byIds(el, lb); if (t) return t; }
    const al = attr(el, 'aria-label');
    if (al && al.trim()) return norm(al);
    const tag = el.tagName;
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') {
      const type = (attr(el, 'type') || '').toLowerCase();
      if (['button', 'submit', 'reset'].includes(type)) return el.value || (type === 'submit' ? 'Submit' : type === 'reset' ? 'Reset' : '');
      if (type === 'image') return attr(el, 'alt') || attr(el, 'value') || 'Submit';
      if (el.labels && el.labels.length) { const t = norm(Array.from(el.labels).map(labelText).join(' ')); if (t) return t; }
      return norm(attr(el, 'title') || attr(el, 'placeholder') || '');
    }
    if (tag === 'IMG' || tag === 'AREA') return norm(attr(el, 'alt') || attr(el, 'title') || '');
    if (tag === 'FIELDSET') { const lg = el.querySelector(':scope > legend'); if (lg) return textOf(lg); }
    if (tag === 'TABLE') { const cap = el.querySelector(':scope > caption'); if (cap) return textOf(cap); }
    if (NAME_FROM_CONTENT.has(role)) {
      const t = textOf(el);
      if (t) return t;
    }
    const title = attr(el, 'title');
    if (title) return norm(title);
    if (role === 'button' || role === 'link' || role === 'clickable') {
      const img = el.querySelector('img[alt]');
      if (img && img.alt) return norm(img.alt);
      const st = el.querySelector('svg title');
      if (st) return norm(st.textContent);
      const lbl = el.querySelector('[aria-label]');
      if (lbl) return norm(attr(lbl, 'aria-label'));
    }
    return '';
  }

  function valueOf(el, role) {
    const tag = el.tagName;
    if (tag === 'INPUT') {
      const type = (el.type || 'text').toLowerCase();
      if (['checkbox', 'radio', 'button', 'submit', 'reset', 'image', 'hidden'].includes(type)) return null;
      if (type === 'password') return el.value ? '********' : '';
      if (type === 'file') return el.files && el.files.length ? Array.from(el.files).map((f) => f.name).join(', ') : '';
      return el.value;
    }
    if (tag === 'TEXTAREA') return el.value;
    if (tag === 'SELECT') return Array.from(el.selectedOptions).map((o) => norm(o.text)).join(', ');
    if (el.isContentEditable && el.hasAttribute('contenteditable')) return textOf(el);
    if (['combobox', 'textbox', 'spinbutton', 'slider', 'progressbar', 'meter'].includes(role)) {
      const v = attr(el, 'aria-valuetext') || attr(el, 'aria-valuenow');
      if (v) return v;
      if (tag === 'PROGRESS' || tag === 'METER') return String(el.value);
    }
    return null;
  }

  function statesOf(el, role) {
    const s = [];
    if (el.disabled || attr(el, 'aria-disabled') === 'true') s.push('disabled');
    if (['checkbox', 'radio', 'switch', 'menuitemcheckbox', 'menuitemradio'].includes(role)) {
      const ac = attr(el, 'aria-checked');
      if (ac === 'mixed' || el.indeterminate) s.push('mixed');
      else s.push((el.tagName === 'INPUT' ? el.checked : ac === 'true') ? 'checked' : 'unchecked');
    }
    if (attr(el, 'aria-selected') === 'true' || (el.tagName === 'OPTION' && el.selected)) s.push('selected');
    const ex = attr(el, 'aria-expanded');
    if (ex === 'true') s.push('expanded'); else if (ex === 'false') s.push('collapsed');
    if (attr(el, 'aria-pressed') === 'true') s.push('pressed');
    if (el.required || attr(el, 'aria-required') === 'true') s.push('required');
    if (el.readOnly || attr(el, 'aria-readonly') === 'true') s.push('readonly');
    if (attr(el, 'aria-invalid') === 'true') s.push('invalid');
    const cur = attr(el, 'aria-current');
    if (cur && cur !== 'false') s.push('current');
    if (doc.activeElement === el) s.push('focused');
    if (role === 'heading') {
      const m = /^H(\d)$/.exec(el.tagName);
      const lvl = attr(el, 'aria-level') || (m ? m[1] : '');
      if (lvl) s.push('level=' + lvl);
    }
    return s;
  }

  function testIdOf(el) {
    for (const a of testIdAttrs) { const v = attr(el, a); if (v) return [a, v]; }
    return null;
  }

  function shortHref(href) {
    try {
      const u = new URL(href, location.href);
      return u.origin === location.origin ? (u.pathname + u.search + u.hash) : u.href;
    } catch (e) { return href; }
  }

  function clickableGeneric(el, style) {
    if (el.hasAttribute('onclick')) return true;
    if (el.hasAttribute('tabindex') && el.tabIndex >= 0) return true;
    if (style.cursor === 'pointer') {
      const p = el.parentElement;
      if (p && getComputedStyle(p).cursor === 'pointer') return false;
      if (el.closest('a[href],button,[role=button],[role=link],label')) return false;
      return true;
    }
    return false;
  }

  function hasInteractiveDescendant(el) {
    return !!el.querySelector('a[href],button,input,select,textarea,[role=button],[role=link],[role=checkbox],[role=tab],[role=menuitem],[tabindex]');
  }

  function inViewport(el) {
    const r = el.getBoundingClientRect();
    return !(r.bottom < 0 || r.right < 0 || r.top > W.innerHeight || r.left > W.innerWidth);
  }

  function refFor(el, role, name) {
    let ref = store.elToRef.get(el);
    if (!ref) { counter += 1; ref = 'e' + counter; store.elToRef.set(el, ref); }
    store.refs.set(ref, el);
    const tid = testIdOf(el);
    newRefs[ref] = [role, name.slice(0, 100), tid ? tid[1] : ''];
    return ref;
  }

  function emit(depth, text) { lines.push([depth, text]); }

  function childrenOf(el) {
    if (el.tagName === 'SLOT') {
      const assigned = el.assignedNodes({ flatten: true });
      return assigned.length ? assigned : Array.from(el.childNodes);
    }
    if (el.shadowRoot) return Array.from(el.shadowRoot.childNodes);
    return Array.from(el.childNodes);
  }

  function isInlineText(n) {
    if (!INLINE.has(n.tagName) || n.shadowRoot) return false;
    if (roleOf(n)) return false;
    if (n.tagName === 'BR' || n.tagName === 'WBR') return true;
    const style = getComputedStyle(n);
    if (style.display === 'none' || style.cursor === 'pointer') return false;
    return !hasInteractiveDescendant(n) && !n.querySelector('img,svg,[role]');
  }

  function visitChildren(el, depth) {
    let buf = '';
    const flush = () => { const t = norm(buf); if (t) emit(depth, '- text ' + q(t, 240)); buf = ''; };
    for (const n of childrenOf(el)) {
      if (n.nodeType === 3) { buf += n.nodeValue; continue; }
      if (n.nodeType !== 1) continue;
      if (n.tagName === 'LABEL' && n.htmlFor && doc.getElementById(n.htmlFor)) continue;
      if (isInlineText(n)) {
        const st = getComputedStyle(n);
        if (st.visibility !== 'hidden') buf += ' ' + (n.tagName === 'BR' ? ' ' : (n.innerText || n.textContent || '')) + ' ';
        continue;
      }
      flush();
      visit(n, depth);
    }
    flush();
  }

  function visit(el, depth) {
    if (el.nodeType !== 1 || SKIP.has(el.tagName)) return;
    visited += 1;
    if (visited > maxNodes) return;
    const style = getComputedStyle(el);
    if (style.display === 'none' || attr(el, 'aria-hidden') === 'true' || el.tagName === 'INPUT' && (attr(el, 'type') || '').toLowerCase() === 'hidden') return;
    const selfHidden = style.visibility === 'hidden' || style.visibility === 'collapse';
    if (style.display !== 'contents' && !selfHidden) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0 && !el.children.length && el.tagName !== 'OPTION') return;
    }
    if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
      emit(depth, '- iframe ' + q(attr(el, 'title') || attr(el, 'name') || attr(el, 'src') || '', 100) + ' (contents listed separately)');
      return;
    }
    let role = selfHidden ? '' : roleOf(el);
    if (!role && !selfHidden && clickableGeneric(el, style)) role = 'clickable';
    if (role && (INTERACTIVE.has(role) || STRUCTURAL.has(role)) && !(viewportOnly && LEAF.has(role) && !inViewport(el))) {
      const name = nameOf(el, role);
      let line = '- ' + role + (name ? ' ' + q(name, 120) : '');
      const val = valueOf(el, role);
      if (val !== null && val !== undefined && val !== '') line += ' value=' + q(val, 100);
      if (el.tagName === 'SELECT') {
        const opts = Array.from(el.options).map((o) => norm(o.text)).filter(Boolean);
        line += ' options=' + q(opts.slice(0, 15).join(' | ') + (opts.length > 15 ? ' | +' + (opts.length - 15) + ' more' : ''), 400);
      }
      if (role === 'link') {
        const href = attr(el, 'href');
        if (href && !/^javascript:/i.test(href)) line += ' url=' + q(shortHref(href), 100);
      }
      const tid = testIdOf(el);
      if (tid && INTERACTIVE.has(role)) line += ' testid=' + q(tid[1], 60);
      if (INTERACTIVE.has(role) && attr(el, 'aria-label') && !['textbox', 'searchbox', 'combobox'].includes(role)) {
        const visible = textOf(el);
        if (visible && visible !== name && !name.includes(visible)) line += ' text=' + q(visible, 80);
      }
      const st = statesOf(el, role);
      if (st.length) line += ' [' + st.join(', ') + ']';
      line += ' [ref=' + refFor(el, role, name) + ']';
      emit(depth, line);
      if (LEAF.has(role) || el.tagName === 'SELECT' || (role === 'clickable' && !hasInteractiveDescendant(el))) return;
      visitChildren(el, depth + 1);
      return;
    }
    visitChildren(el, depth);
  }

  function stableId(id) {
    return !!id && !/\d{4,}|[0-9a-f]{8,}|^:r|^ember|^ext-|^react-|^mui-|^radix-|^headlessui-|^__|^\d/i.test(id);
  }

  function cssPath(el) {
    const parts = [];
    let e = el;
    while (e && e.nodeType === 1 && e !== doc.documentElement && parts.length < 10) {
      if (e.id && stableId(e.id)) { parts.unshift('#' + CSS.escape(e.id)); break; }
      let sel = e.tagName.toLowerCase();
      const p = e.parentElement;
      if (p) {
        const same = Array.from(p.children).filter((c) => c.tagName === e.tagName);
        if (same.length > 1) sel += ':nth-of-type(' + (same.indexOf(e) + 1) + ')';
      }
      parts.unshift(sel);
      e = p;
    }
    return parts.join(' > ');
  }

  if (opts.describe) {
    const el = opts.describe;
    let role = roleOf(el) || '';
    if (!role && clickableGeneric(el, getComputedStyle(el))) role = 'clickable';
    const name = role ? nameOf(el, role) : '';
    let label = '';
    if (el.labels && el.labels.length) label = norm(Array.from(el.labels).map(labelText).join(' '));
    return {
      tag: el.tagName.toLowerCase(), role, name: name.slice(0, 120), testid: testIdOf(el),
      id: stableId(el.id) ? el.id : '', label, placeholder: attr(el, 'placeholder') || '',
      text: textOf(el).slice(0, 100), css: cssPath(el), name_attr: attr(el, 'name') || '',
      ref: store.elToRef.get(el) || '',
    };
  }

  const root = opts.root || doc.body || doc.documentElement;
  if (root) {
    if (opts.root) visit(root, 0); else visitChildren(root, 0);
  }

  let selected = lines;
  if (filter) {
    const parents = new Array(lines.length).fill(-1);
    const stack = [];
    lines.forEach((ln, i) => {
      while (stack.length && lines[stack[stack.length - 1]][0] >= ln[0]) stack.pop();
      parents[i] = stack.length ? stack[stack.length - 1] : -1;
      stack.push(i);
    });
    const keep = new Set();
    lines.forEach((ln, i) => {
      if (!ln[1].toLowerCase().includes(filter)) return;
      for (let a = i; a >= 0; a = parents[a]) keep.add(a);
      const p = parents[i];
      if (p >= 0) {
        for (let k = p + 1, n = 0; k < lines.length && lines[k][0] > lines[p][0] && n < 15; k++, n++) keep.add(k);
      }
    });
    selected = lines.filter((_, i) => keep.has(i));
  }

  const out = [];
  let used = 0;
  let truncated = 0;
  for (const [d, t] of selected) {
    const line = '  '.repeat(d) + t;
    if (used + line.length + 1 > maxChars) { truncated += 1; continue; }
    out.push(line);
    used += line.length + 1;
  }

  const modals = [];
  doc.querySelectorAll('dialog[open],[aria-modal="true"],[role="dialog"],[role="alertdialog"]').forEach((d) => {
    const st = getComputedStyle(d);
    if (st.display !== 'none' && st.visibility !== 'hidden' && d.getBoundingClientRect().height > 0) {
      modals.push(norm(nameOf(d, 'dialog') || textOf(d).slice(0, 80)));
    }
  });
  const alerts = [];
  doc.querySelectorAll('[role="alert"],[role="status"],[aria-live="assertive"],[aria-live="polite"]').forEach((a) => {
    const t = textOf(a);
    if (t && getComputedStyle(a).display !== 'none') alerts.push(t.slice(0, 200));
  });

  store.counter = counter;
  return {
    text: out.join('\n'),
    refs: newRefs,
    max: counter,
    truncated: truncated,
    nodes: visited,
    modals: modals.slice(0, 5),
    alerts: Array.from(new Set(alerts)).slice(0, 8),
  };
}
