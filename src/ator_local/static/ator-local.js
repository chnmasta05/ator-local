/* ator-local: send this page's searches to the local server and show live indexer status. */
/* global API_BASE: declared by ATor's search.js, which reads it on every search. */
API_BASE = window.location.origin;

(function () {
  'use strict';

  var banner = document.getElementById('search-status');
  if (banner && banner.querySelector('.building')) banner.style.display = 'none';

  var box = document.createElement('div');
  box.id = 'ator-local-status';
  box.style.cssText = 'max-width:800px;box-sizing:border-box;margin:-16px auto 24px;padding:12px 14px;' +
    'border:1px solid var(--border);border-radius:8px;background:var(--bg2);' +
    'font-size:13px;line-height:1.7;color:var(--text2);';
  var bar = document.querySelector('.search-bar');
  if (bar && bar.parentNode) bar.parentNode.insertBefore(box, bar.nextSibling);
  else document.body.appendChild(box);

  function num(x) { return Number(x || 0).toLocaleString(); }
  function bytes(b) {
    b = Number(b || 0);
    return b >= 1e12 ? (b / 1e12).toFixed(2) + ' TB' : (b / 1e9).toFixed(1) + ' GB';
  }
  function ago(iso) {
    if (!iso) return 'never';
    var s = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000));
    if (s < 90) return s + ' s ago';
    if (s < 5400) return Math.round(s / 60) + ' min ago';
    return Math.round(s / 3600) + ' h ago';
  }
  function short(name) {
    return String(name || '').replace(/^annas_archive_meta__aacid__/, '').replace(/\.jsonl(\.seekable)?\.zst$/, '');
  }
  function row(label, value, color) {
    var line = document.createElement('div');
    var k = document.createElement('span');
    k.textContent = label;
    k.style.cssText = 'display:inline-block;min-width:110px;color:var(--text);';
    var v = document.createElement('span');
    v.textContent = value;
    if (color) v.style.color = color;
    line.appendChild(k);
    line.appendChild(v);
    box.appendChild(line);
  }

  function render(s) {
    box.textContent = '';
    var src = s.sources || {};
    row('Search', s.search_ready ? 'live: covers everything indexed so far' : 'not ready yet: nothing indexed',
        s.search_ready ? 'var(--green)' : 'var(--orange)');
    row('Index', num(s.records) + ' records from ' + (src.indexed || 0) + ' files' +
        (src.partial ? ' (+' + src.partial + ' partial)' : '') + ' · ' + bytes(s.db_bytes));

    var c = s.current, work;
    if (s.state === 'indexing' && c) {
      work = c.note ? short(c.file) + ': ' + c.note :
        short(c.file) + ': ' + (c.progress * 100).toFixed(1) + '% · ' + num(c.records) + ' records · ' +
        num(c.rate) + '/s (file ' + c.position + ' of ' + c.of + ')';
    } else {
      work = {starting: 'starting', idle: 'waiting for downloads to finish', indexing: 'indexing',
              optimizing: 'merging the search index so searches need fewer disk reads',
              error: 'error: ' + (s.last_error || 'see the indexer log')}[s.state] || s.state;
    }
    row('Indexer', work, s.state === 'error' ? 'var(--red)' : null);

    var t = s.torrents;
    if (t) {
      row('Downloads', t.complete + ' of ' + t.wanted + ' metadata torrents done · ' + t.downloading +
          ' downloading · ' + bytes(t.bytes_left) + ' left · priority wave ' + t.waves_started + ' of ' + t.waves);
    }
    if (src.unsupported) row('Skipped', src.unsupported + ' files in formats the indexer does not read (seeded only)');
    if (s.list_error) row('Torrent list', 'could not refresh: ' + s.list_error, 'var(--orange)');
    row('Updated', ago(s.updated));
  }

  function poll() {
    fetch('/api/status', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () { box.textContent = 'Local index status unavailable.'; });
  }
  poll();
  setInterval(poll, 10000);
})();
